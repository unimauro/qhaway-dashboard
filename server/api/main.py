"""QHAWAY API — sirve el presupuesto público (SIAF-MEF) desde PostgreSQL.
Devuelve las mismas formas JSON que consume el dashboard estático, más un
endpoint de cubo OLAP. Datos estáticos por año → cacheados en memoria.
"""
import os
import re
import ssl
import time
import functools
import smtplib
from email.message import EmailMessage
from email.headerregistry import Address
from email.policy import default as EMAIL_POLICY
from collections import deque
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
import httpx
import psycopg
from psycopg.rows import dict_row

DB = os.environ["DATABASE_URL"]
ORIGINS = [o.strip() for o in os.environ.get("CORS_ORIGINS", "*").split(",") if o.strip()]
API_KEY = os.environ.get("QHAWAY_API_KEY", "").strip()      # gate de consumo (header X-API-Key)
RATE_MAX = int(os.environ.get("RATE_MAX", "120"))            # req por ventana
RATE_WINDOW = int(os.environ.get("RATE_WINDOW", "60"))       # segundos
# Ninacha (IA): key OCULTA en el servidor; el cliente nunca la ve. Modelo gratuito de OpenRouter.
OPENROUTER_KEY = os.environ.get("OPENROUTER_KEY", "").strip()
OR_MODEL = os.environ.get("OR_MODEL", "openai/gpt-oss-120b:free")
# Buzón de contacto: envía por submission autenticada al exim del host
# (el contenedor lo alcanza por host.docker.internal). La cuenta emisora tiene DKIM
# → el correo llega a bandeja, no a spam. Credenciales OCULTAS en el .env del server.
CONTACTO_TO = os.environ.get("CONTACTO_TO", "waitasumaq@gmail.com")
CONTACTO_CC = os.environ.get("CONTACTO_CC", "carlos@cardenas.pe")  # copia
# Buzón-archivo PROPIO del portal: copia oculta (BCC) que se acumula en un mailbox real
# (qhaway@qhaway.org) → se puede ver por webmail. Cada dashboard tiene su propio buzón.
CONTACTO_ARCHIVE = os.environ.get("CONTACTO_ARCHIVE", "qhaway@qhaway.org")
SMTP_HOST = os.environ.get("SMTP_HOST", "host.docker.internal")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_FROM = os.environ.get("SMTP_FROM", "qhaway@tiktuy.net")
SMTP_USER = os.environ.get("SMTP_USER", "").strip()
SMTP_PASS = os.environ.get("SMTP_PASS", "").strip()
# Token para LEER los mensajes guardados (/api/contactos). Si está vacío, el endpoint
# queda deshabilitado (404). Se pone en el .env del server, nunca en git.
CONTACTOS_TOKEN = os.environ.get("CONTACTOS_TOKEN", "").strip()
# Límite DEDICADO y estricto para el buzón (mucho más bajo que el general): evita
# que se use como mailbomb contra el destinatario fijo y quemar la reputación DKIM.
CONTACT_MAX = int(os.environ.get("CONTACT_MAX", "4"))          # mensajes…
CONTACT_WINDOW = int(os.environ.get("CONTACT_WINDOW", "3600"))  # …por hora por IP
# Detrás de un proxy de confianza (Caddy / HestiaCP) que SIEMPRE añade el IP real al
# final de X-Forwarded-For. Tomamos el ÚLTIMO hop (no el primero, que el cliente puede
# falsificar para evadir el rate-limit). Si algún día se expone directo, poner a "0".
TRUST_PROXY = os.environ.get("TRUST_PROXY", "1") == "1"

_CTRL_CHARS = re.compile(r"[\r\n\t\x00-\x1f\x7f]")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _hdr(v: str) -> str:
    """Colapsa CR/LF y caracteres de control a un espacio → sin inyección de cabeceras."""
    return _CTRL_CHARS.sub(" ", v).strip()


def client_ip(request) -> str:
    """IP real del cliente. Con proxy de confianza usamos el ÚLTIMO hop de XFF
    (lo pone el proxy); el primero lo controla el cliente y es falsificable."""
    if TRUST_PROXY:
        xff = request.headers.get("x-forwarded-for", "")
        if xff:
            return xff.split(",")[-1].strip()
    return request.client.host if request.client else "?"
# El tier gratuito de OpenRouter se satura (429) o deprecia modelos: probamos varios en orden
# hasta que uno responda. Todos verificados disponibles y :free.
_OR_LIST = [OR_MODEL, "openai/gpt-oss-120b:free", "google/gemma-4-31b-it:free",
            "nvidia/nemotron-3-super-120b-a12b:free", "meta-llama/llama-3.3-70b-instruct:free"]
_seen: set = set()
# Máximo 3 modelos en cadena (con timeout corto): evita que un request a Ninacha
# ocupe un worker por minutos si el tier gratuito está saturado.
OR_FALLBACKS = [m for m in _OR_LIST if m and not (m in _seen or _seen.add(m))][:3]
OR_TIMEOUT = 12  # segundos por intento

API_DESC = """
**API pública del Observatorio QHAWAY** — presupuesto público del Perú (SIAF-MEF) e
inteligencia territorial distrital, como **datos abiertos** para investigación y reutilización.

- **Fuente:** MEF — Consulta del Gasto / Datos Abiertos (SIAF), cargada en PostgreSQL propio.
- **Cobertura:** serie nacional y regional 2004-2026; detalle distrital por año (en expansión).
- **Atribución territorial:** por *destino* (META, a nivel departamento) y por *ejecutora* (distrito).
- **Licencia:** datos bajo CC BY 4.0. Cita: «Observatorio QHAWAY (FIEECS-UNI), a partir de SIAF-MEF».
- **Uso justo:** la API es de solo lectura, con límite de tasa por IP. Si necesitas volúmenes grandes,
  descarga los JSON o escríbenos.

Cualquiera puede construir sobre estos datos: esta documentación interactiva (OpenAPI) es,
en sí misma, un entregable académico del observatorio.
"""

TAGS = [
    {"name": "Sistema", "description": "Estado del servicio y metadatos."},
    {"name": "Presupuesto", "description": "Series y agregados del gasto público (PIA/PIM/Devengado/Girado)."},
    {"name": "Territorio", "description": "Detalle por distrito (ejecutora) y por destino territorial (META)."},
    {"name": "OLAP", "description": "Cubo: cruces arbitrarios año × dimensión × nivel × territorio."},
    {"name": "IA", "description": "Ninacha, asistente del observatorio."},
]

app = FastAPI(
    title="QHAWAY API",
    version="1.1",
    description=API_DESC,
    openapi_tags=TAGS,
    contact={"name": "Observatorio QHAWAY · FIEECS-UNI", "url": "https://unimauro.github.io/qhaway-dashboard/"},
    license_info={"name": "CC BY 4.0", "url": "https://creativecommons.org/licenses/by/4.0/"},
)
# Orígenes EXPLÍCITOS por defecto (no `*`): aunque no usamos cookies, evita que cualquier
# web lea la API portando una X-API-Key si algún día se activa el gate.
DEFAULT_ORIGINS = [
    "https://unimauro.github.io", "https://qhaway.org", "https://www.qhaway.org",
    "https://qhaway.tunky.net", "http://localhost:5173",
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=(ORIGINS if ORIGINS and ORIGINS != ["*"] else DEFAULT_ORIGINS),
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type", "X-API-Key"],
)

# --- Seguridad: API key + rate limiting por IP (en memoria) ---
_hits: dict[str, deque] = {}


@app.middleware("http")
async def guard(request: Request, call_next):
    path = request.url.path
    # El preflight CORS (OPTIONS) no lleva la API key → no lo bloqueamos.
    if path.startswith("/api/") and request.method != "OPTIONS":
        # 0) Cap de tamaño de cuerpo (barato, antes de parsear): evita que un POST
        #    gigante se bufferice en RAM en un VPS compartido.
        cl = request.headers.get("content-length", "")
        if cl.isdigit() and int(cl) > 64 * 1024:
            return JSONResponse({"detail": "Cuerpo demasiado grande"}, status_code=413)
        # 1) API key (si está configurada)
        if API_KEY:
            sent = request.headers.get("x-api-key") or request.query_params.get("key", "")
            if sent != API_KEY:
                return JSONResponse({"detail": "API key requerida o inválida"}, status_code=401)
        # 2) rate limiting por IP (ventana deslizante), con IP real por último hop
        ip = client_ip(request)
        now = time.time()
        dq = _hits.setdefault(ip, deque())
        while dq and dq[0] < now - RATE_WINDOW:
            dq.popleft()
        if not dq:
            # IP ociosa: no dejes el bucket vacío acumulándose en memoria.
            del _hits[ip]
            dq = _hits.setdefault(ip, deque())
        if len(dq) >= RATE_MAX:
            return JSONResponse({"detail": "Demasiadas solicitudes, intenta en un momento"}, status_code=429)
        dq.append(now)
    return await call_next(request)


def q(sql: str, params=()):
    with psycopg.connect(DB, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall()


# --- Caché en memoria con TTL ---
# Los datos por año son inmutables una vez cargados, así que cachearlos es seguro.
# A diferencia del lru_cache anterior: (1) TTL, para que aparezcan años nuevos tras la
# migración sin reiniciar; (2) NUNCA cacheamos resultados vacíos (el bug previo cacheaba
# el [] de un año aún no cargado y lo servía para siempre).
CACHE_TTL = int(os.environ.get("CACHE_TTL", "900"))   # 15 min
CACHE_MAX = int(os.environ.get("CACHE_MAX", "500"))   # tope de entradas (anti-crecimiento)
_cache: dict = {}


def ttl_cache(fn):
    @functools.wraps(fn)
    def wrap(*args, **kwargs):
        # FastAPI pasa los path params como keyword args → la clave debe incluirlos.
        key = (fn.__name__, args, tuple(sorted(kwargs.items())))
        hit = _cache.get(key)
        now = time.time()
        if hit and hit[0] > now:
            return hit[1]
        val = fn(*args, **kwargs)
        if val:  # no cachear vacíos/None → reintenta hasta que la migración cargue el año
            # Cap de tamaño: ante un atacante iterando parámetros basura, descarta la
            # entrada más antigua en vez de crecer sin límite (dict preserva inserción).
            if len(_cache) >= CACHE_MAX:
                _cache.pop(next(iter(_cache)), None)
            _cache[key] = (now + CACHE_TTL, val)
        return val
    return wrap


# Datos por año, inmutables → el navegador/CDN pueden cachear duro.
CACHE_YEAR = "public, max-age=86400, stale-while-revalidate=604800"
# Meta cambia conforme la migración carga años → caché corto.
CACHE_META = "public, max-age=60"


@app.get("/", tags=["Sistema"], summary="Índice de la API")
def root():
    return {
        "api": "QHAWAY — Observatorio del Presupuesto Público del Perú",
        "estado": "ok",
        "docs": "https://qhaway.tunky.net/docs",
        "redoc": "https://qhaway.tunky.net/redoc",
        "openapi": "https://qhaway.tunky.net/openapi.json",
        "endpoints": ["/health", "/api/meta", "/api/serie-nacional", "/api/por-distrito/{año}",
                      "/api/por-funcion/{año}", "/api/por-sector/{año}", "/api/por-nivel/{año}",
                      "/api/flujo-fases/{año}", "/api/por-departamento-historico",
                      "/api/explorador-funcion-meta/{año}", "/api/explorador-fuente-meta/{año}",
                      "/api/cubo?year=&dimension=&nivel=&departamento=",
                      "/api/por-categoria/{año}", "/api/por-tipo-gasto/{año}", "/api/dim-values",
                      "/api/cubo-n?year=&dim=&by=&measure=",
                      "/api/drill?year=&nivel=&categoria=&programa=&funcion=&departamento=&provincia=&distrito=",
                      "/api/por-programa-historico?desde=&hasta=&code=",
                      "/api/programa-territorio-clima?desde=&hasta=&code=",
                      "/api/clima-tematico?desde=&hasta=", "/api/mitigacion?desde=&hasta=",
                      "/api/riesgos", "/api/cortes", "/api/gasto-fen?detalle=0|1"],
        "dashboard": "https://unimauro.github.io/qhaway-dashboard/",
        "fuente": "MEF — Consulta del Gasto (datos abiertos), cargado en PostgreSQL propio (FIEECS-UNI).",
        "licencia": "CC BY 4.0",
    }


@app.get("/health", tags=["Sistema"], summary="Salud del servicio y la base de datos")
def health():
    try:
        q("SELECT 1 AS ok")
        return {"status": "ok"}
    except Exception:  # noqa: BLE001
        # No filtrar el detalle del error de DB al cliente.
        raise HTTPException(503, "base de datos no disponible")


# Años <2012: certificado/devengado/girado en la DB vienen del scraper de la Consulta Amigable,
# que en esos años desalineaba columnas (Compromiso y Avance % en lugar de Certificado/Devengado/
# Girado). Aunque falte la migración/limpieza, la API devuelve null para esas fases (no basura) y
# omite las filas de 2005 sin PIA (año desalineado). Ver server/loader/migraciones/001_pre2012.sql.
ANO_CONFIABLE = 2012
_FASES_EJEC = ("CASE WHEN ano < 2012 THEN NULL ELSE certificado END AS certificado, "
               "CASE WHEN ano < 2012 THEN NULL ELSE devengado END AS devengado, "
               "CASE WHEN ano < 2012 THEN NULL ELSE girado END AS girado")
_SIN_2005_ROTO = "NOT (ano = 2005 AND COALESCE(pia, 0) = 0)"


def _cortes():
    """{año: 'YYYY-MM-DD'} del último archivo del MEF cargado por año (carga_log).
    Fecha = Last-Modified del archivo del MEF; si no se conoce, la fecha de carga."""
    try:
        rows = q("SELECT DISTINCT ON (ano) ano, "
                 "to_char(COALESCE(last_modified, cargado_en) AT TIME ZONE 'UTC','YYYY-MM-DD') AS d, "
                 "COALESCE(last_modified, cargado_en) AS ts "
                 "FROM carga_log ORDER BY ano, cargado_en DESC")
    except psycopg.errors.UndefinedTable:
        return {}, None
    if not rows:
        return {}, None
    ult = max(rows, key=lambda r: r["ts"])
    return {str(r["ano"]): r["d"] for r in rows}, ult["d"]


@app.get("/api/meta", tags=["Sistema"], summary="Años disponibles, último corte y fases")
@ttl_cache
def meta():
    years = [r["ano"] for r in q(f"SELECT DISTINCT ano FROM gasto_nacional WHERE {_SIN_2005_ROTO} ORDER BY ano")]
    dyears = [r["ano"] for r in q("SELECT DISTINCT ano FROM gasto_distrito ORDER BY ano DESC")]
    cortes, last = _cortes()
    return {
        "years": years,
        "latestYear": max(years) if years else None,
        "distritoYears": dyears,
        # Corte REAL: Last-Modified más reciente de los archivos del MEF cargados (carga_log).
        # Nunca la fecha de hoy. null si aún no hay registro de cargas.
        "lastUpdate": last,
        "cortes": cortes,
        "anoConfiableDesde": ANO_CONFIABLE,
        "fases": ["pia", "pim", "certificado", "devengado", "girado"],
        "fuente": "MEF — Presupuesto y Ejecución de Gasto (ZIP/CSV anual de datos abiertos), cargado en PostgreSQL propio.",
    }


@app.get("/api/serie-nacional", tags=["Presupuesto"], summary="Serie nacional anual (2004-2026)")
@ttl_cache
def serie_nacional():
    return q(f"SELECT ano AS year, pia, pim, {_FASES_EJEC} FROM gasto_nacional "
             f"WHERE {_SIN_2005_ROTO} ORDER BY ano")


@app.get("/api/por-departamento-historico", tags=["Presupuesto"],
         summary="Serie por departamento de destino (META), 2004-2026")
@ttl_cache
def depto_hist():
    return q(f"SELECT ano AS year, ubigeo, departamento, pia, pim, {_FASES_EJEC} "
             f"FROM gasto_depto_hist WHERE {_SIN_2005_ROTO} ORDER BY ano, ubigeo")


@ttl_cache
def _por_distrito(year: int):
    return q("SELECT ubigeo, departamento, provincia, distrito, nivel, pia, pim, devengado, girado "
             "FROM gasto_distrito WHERE ano=%s", (year,))


@app.get("/api/por-distrito/{year}", tags=["Territorio"],
         summary="Detalle distrital por ejecutora (PIM/devengado por ubigeo)")
def por_distrito(year: int, response: Response):
    rows = _por_distrito(year)
    if not rows:
        raise HTTPException(404, f"sin datos distritales para {year}")
    response.headers["Cache-Control"] = CACHE_YEAR
    return rows


@app.get("/api/por-funcion/{year}", tags=["Presupuesto"], summary="Gasto por función (año)")
@ttl_cache
def por_funcion(year: int):
    return q("SELECT funcion, pim, devengado, girado FROM gasto_funcion WHERE ano=%s ORDER BY pim DESC", (year,))


@app.get("/api/por-sector/{year}", tags=["Presupuesto"], summary="Gasto por sector (año)")
@ttl_cache
def por_sector(year: int):
    return q("SELECT sector, pim, devengado FROM gasto_sector WHERE ano=%s ORDER BY pim DESC", (year,))


@app.get("/api/por-nivel/{year}", tags=["Presupuesto"], summary="Gasto por nivel de gobierno (año)")
@ttl_cache
def por_nivel(year: int):
    return q("SELECT ano AS year, nivel, pia, pim, devengado, girado FROM gasto_nivel WHERE ano=%s", (year,))


@app.get("/api/flujo-fases/{year}", tags=["Presupuesto"], summary="Fases del gasto (PIA→PIM→…→Girado)")
@ttl_cache
def flujo(year: int):
    r = q(f"SELECT pia, pim, {_FASES_EJEC} FROM gasto_nacional WHERE ano=%s AND {_SIN_2005_ROTO}", (year,))
    if not r:
        raise HTTPException(404, f"sin datos para {year}")
    return r[0]


# ---------------------------------------------------------------------------------------------
# Datasets temáticos (programas presupuestales, clima, mitigación, riesgos/El Niño, cortes).
# Los carga server/loader/load_tematico.py desde los JSON de public/data. Cada endpoint devuelve
# EXACTAMENTE la misma forma (y orden) que el archivo estático, para que el front solo cambie el
# origen. Los filtros opcionales (desde/hasta/code) solo recortan filas.
# Tras una carga: `docker restart qhaway-api` o POST /api/admin/cache-clear (con CACHE_TOKEN).
CACHE_TEMATICO = "public, max-age=3600, stale-while-revalidate=86400"


def _q_opt(sql: str, params=()):
    """Como q(), pero si la tabla aún no existe (loader no corrido) devuelve []."""
    try:
        return q(sql, params)
    except psycopg.errors.UndefinedTable:
        return []


def _rango(desde, hasta):
    for v in (desde, hasta):
        if v is not None and not (1990 <= v <= 2100):
            raise HTTPException(422, "año fuera de rango")
    return (desde if desde is not None else 0), (hasta if hasta is not None else 9999)


def _servir(rows, response: Response, nombre: str):
    if not rows:
        raise HTTPException(404, f"sin datos de {nombre} (¿corrió load_tematico.py?)")
    response.headers["Cache-Control"] = CACHE_TEMATICO
    return rows


@ttl_cache
def _programa_hist(desde: int, hasta: int, code: str):
    return _q_opt("SELECT ano AS year, code, programa, pia, pim, certificado, devengado, girado "
                  "FROM gasto_programa WHERE ano BETWEEN %s AND %s AND (%s = '' OR code = %s) "
                  "ORDER BY orden", (desde, hasta, code, code))


@app.get("/api/por-programa-historico", tags=["Presupuesto"],
         summary="Programas presupuestales por año (= por-programa-historico.json)")
def por_programa_historico(response: Response, desde: int | None = None, hasta: int | None = None,
                           code: str = ""):
    d, h = _rango(desde, hasta)
    return _servir(_programa_hist(d, h, code.strip()[:8]), response, "programas")


@ttl_cache
def _programa_depto(desde: int, hasta: int, code: str):
    return _q_opt("SELECT ano AS year, code, programa, ubigeo, departamento, pim, devengado "
                  "FROM gasto_programa_depto WHERE ano BETWEEN %s AND %s AND (%s = '' OR code = %s) "
                  "ORDER BY orden", (desde, hasta, code, code))


@app.get("/api/programa-territorio-clima", tags=["Territorio"],
         summary="Programas de clima/riesgo (p. ej. PP 0068) por departamento (= programa-territorio-clima.json)")
def programa_territorio_clima(response: Response, desde: int | None = None, hasta: int | None = None,
                              code: str = ""):
    d, h = _rango(desde, hasta)
    return _servir(_programa_depto(d, h, code.strip()[:8]), response, "programa-territorio")


@ttl_cache
def _clima(desde: int, hasta: int):
    return _q_opt("SELECT ano AS year, code, nombre, pia, pim, devengado, girado, medida, atribucion, corte "
                  "FROM clima_tematico WHERE ano BETWEEN %s AND %s ORDER BY orden", (desde, hasta))


@app.get("/api/clima-tematico", tags=["Presupuesto"],
         summary="Gasto climático oficial: adaptación/mitigación × directa/indirecta (= clima-tematico.json)")
def clima_tematico(response: Response, desde: int | None = None, hasta: int | None = None):
    d, h = _rango(desde, hasta)
    return _servir(_clima(d, h), response, "clima")


@ttl_cache
def _doc(archivo: str):
    r = _q_opt("SELECT doc::text AS t FROM documento_json WHERE archivo=%s", (archivo,))
    return r[0]["t"] if r else None


def _ano_de(r):
    if isinstance(r, dict):
        for k in ("year", "ano", "anio", "año"):
            v = r.get(k)
            if isinstance(v, int) or (isinstance(v, str) and v.isdigit()):
                return int(v)
    return None


@app.get("/api/mitigacion", tags=["Presupuesto"],
         summary="Serie de mitigación (= mitigacion-2021-2027.json); ?desde=&hasta= recorta los registros con año")
def mitigacion(response: Response, desde: int | None = None, hasta: int | None = None):
    import json as _json
    txt = _doc("mitigacion")
    if not txt:
        raise HTTPException(404, "sin datos de mitigación (¿corrió load_tematico.py?)")
    if desde is None and hasta is None:
        return Response(content=txt, media_type="application/json",
                        headers={"Cache-Control": CACHE_TEMATICO})
    d, h = _rango(desde, hasta)
    doc = _json.loads(txt)

    def recorta(lst):
        return [r for r in lst if _ano_de(r) is None or d <= _ano_de(r) <= h]
    doc = recorta(doc) if isinstance(doc, list) else {
        k: (recorta(v) if isinstance(v, list) else v) for k, v in doc.items()}
    response.headers["Cache-Control"] = CACHE_TEMATICO
    return doc


@app.get("/api/gasto-fen", tags=["Presupuesto"],
         summary="Partida FEN: gasto de emergencia por El Niño (= gasto-fen.json). NO es el PP 0068. "
                 "Sin ?detalle=1 omite 'filas' (desglose año × pliego × dispositivo × departamento)")
def gasto_fen(detalle: int = 0):
    import json as _json
    txt = _doc("gasto-fen")
    if not txt:
        raise HTTPException(404, "sin datos de la partida FEN (¿corrió load_tematico.py?)")
    if detalle:
        return Response(content=txt, media_type="application/json", headers={"Cache-Control": CACHE_TEMATICO})
    doc = _json.loads(txt)
    doc.pop("filas", None)
    return Response(content=_json.dumps(doc, ensure_ascii=False), media_type="application/json",
                    headers={"Cache-Control": CACHE_TEMATICO})


@app.get("/api/riesgos", tags=["Territorio"],
         summary="Riesgos por región y estado de El Niño (= riesgos.json)")
def riesgos():
    txt = _doc("riesgos")
    if not txt:
        raise HTTPException(404, "sin datos de riesgos (¿corrió load_tematico.py?)")
    return Response(content=txt, media_type="application/json", headers={"Cache-Control": CACHE_TEMATICO})


@ttl_cache
def _cortes_dataset():
    rows = _q_opt("SELECT dataset, anios, to_char(fecha_corte,'YYYY-MM-DD') AS fecha_corte, fuente, generado "
                  "FROM corte_dataset ORDER BY orden, dataset")
    return {r["dataset"]: {"anios": r["anios"], "fecha_corte": r["fecha_corte"], "fuente": r["fuente"],
                           "generado": r["generado"]} for r in rows}


@app.get("/api/cortes", tags=["Sistema"], summary="Fecha de corte por dataset (= cortes.json)")
def cortes(response: Response):
    return _servir(_cortes_dataset(), response, "cortes")


# Limpieza del caché en memoria tras una carga (alternativa a `docker restart qhaway-api`).
# Token: CACHE_TOKEN (o QHAWAY_API_KEY si no hay). Sin ninguno, el endpoint no existe (404).
CACHE_TOKEN = os.environ.get("CACHE_TOKEN", "").strip() or API_KEY


@app.post("/api/admin/cache-clear", include_in_schema=False)
def cache_clear(request: Request):
    import hmac
    sent = request.headers.get("x-cache-token") or request.headers.get("x-api-key") or ""
    if not CACHE_TOKEN or not hmac.compare_digest(sent, CACHE_TOKEN):
        raise HTTPException(404, "Not Found")
    n = len(_cache)
    _cache.clear()
    return {"ok": True, "entradas_borradas": n}


@app.get("/api/explorador-funcion-meta/{year}", tags=["Territorio"],
         summary="Función × departamento de destino (META) × nivel")
@ttl_cache
def expl_funcion(year: int):
    return q("SELECT ubigeo, departamento, funcion, nivel, pim, devengado "
             "FROM gasto_meta_funcion WHERE ano=%s", (year,))


@app.get("/api/explorador-fuente-meta/{year}", tags=["Territorio"],
         summary="Fuente de financiamiento × departamento de destino (META) × nivel")
@ttl_cache
def expl_fuente(year: int):
    return q("SELECT ubigeo, departamento, fuente, nivel, pim, devengado "
             "FROM gasto_meta_fuente WHERE ano=%s", (year,))


@ttl_cache
def _cubo(year: int, dimension: str, nivel: str | None, departamento: str | None):
    tbl = "gasto_meta_funcion" if dimension == "funcion" else "gasto_meta_fuente"
    col = "funcion" if dimension == "funcion" else "fuente"
    where = ["ano=%s"]
    params: list = [year]
    if nivel:
        where.append("nivel=%s"); params.append(nivel)
    if departamento:
        where.append("departamento=%s"); params.append(departamento)
    sql = (f"SELECT {col} AS clave, SUM(pim) pim, SUM(devengado) devengado "
           f"FROM {tbl} WHERE {' AND '.join(where)} GROUP BY 1 ORDER BY 2 DESC")
    return q(sql, tuple(params))


@app.get("/api/cubo", tags=["OLAP"],
         summary="Cubo OLAP: cruce año × dimensión × nivel × departamento")
def cubo(year: int, response: Response, dimension: str = "funcion",
         nivel: str | None = None, departamento: str | None = None):
    """Cubo OLAP simple: cruza año × dimensión (funcion|fuente) × nivel × departamento (destino META)."""
    _check_year(year)
    if dimension not in ("funcion", "fuente"):
        raise HTTPException(400, "dimension debe ser funcion o fuente")
    rows = _cubo(year, dimension, nivel, departamento)
    response.headers["Cache-Control"] = CACHE_YEAR
    return rows


_PIVOT_DIM = {"funcion": ("gasto_meta_funcion", "funcion"), "fuente": ("gasto_meta_fuente", "fuente")}
_PIVOT_BY = {"nivel", "departamento"}
_PIVOT_MEASURE = {"pim", "devengado"}


def _check_year(year: int):
    # Rechaza años absurdos: evita escaneos/caché por parámetros basura iterados.
    if not (2004 <= year <= 2030):
        raise HTTPException(400, "año fuera de rango (2004-2030)")


@ttl_cache
def _cubo_pivot(year: int, dim: str, by: str, measure: str):
    # Validación interna (defensa en profundidad): la función que CONSTRUYE el SQL no
    # depende de que el caller haya validado dim/by/measure antes de interpolarlos.
    if dim not in _PIVOT_DIM or by not in _PIVOT_BY or measure not in _PIVOT_MEASURE:
        raise HTTPException(400, "parámetros de pivote inválidos")
    tbl, dcol = _PIVOT_DIM[dim]
    sql = (f"SELECT {dcol} AS fila, {by} AS col, SUM({measure}) v "
           f"FROM {tbl} WHERE ano=%s GROUP BY 1,2")
    return q(sql, (year,))


@app.get("/api/cubo-pivot", tags=["OLAP"],
         summary="Pivote OLAP 2D en vivo: dimensión (filas) × eje (columnas)")
def cubo_pivot(year: int, response: Response, dim: str = "funcion",
               by: str = "nivel", measure: str = "pim"):
    """Tabla cruzada en vivo: `dim` (funcion|fuente) en filas × `by` (nivel|departamento) en
    columnas, midiendo `measure` (pim|devengado), por destino territorial (META) y año.
    Devuelve {columnas, filas:[{clave, total, valores:{col:val}}]} ordenadas por total desc."""
    _check_year(year)
    if dim not in _PIVOT_DIM or by not in _PIVOT_BY or measure not in _PIVOT_MEASURE:
        raise HTTPException(400, "Parámetros: dim=funcion|fuente, by=nivel|departamento, measure=pim|devengado")
    rows = _cubo_pivot(year, dim, by, measure)
    cols: dict[str, float] = {}
    filas: dict[str, dict] = {}
    for r in rows:
        fila, col, v = r["fila"] or "—", r["col"] or "—", float(r["v"] or 0)
        cols[col] = cols.get(col, 0.0) + v
        f = filas.setdefault(fila, {"clave": fila, "total": 0.0, "valores": {}})
        f["total"] += v
        f["valores"][col] = round(f["valores"].get(col, 0.0) + v, 2)
    columnas = [c for c, _ in sorted(cols.items(), key=lambda kv: -kv[1])]
    filas_ord = sorted(filas.values(), key=lambda f: -f["total"])
    for f in filas_ord:
        f["total"] = round(f["total"], 2)
    response.headers["Cache-Control"] = CACHE_YEAR
    return {"year": year, "dim": dim, "by": by, "measure": measure,
            "columnas": columnas, "filas": filas_ord}


# --- Resúmenes pre-sumarizados desde el cubo granular (categoría, tipo de gasto, cubo-N) ---
# El portal sirve estas tablas pequeñas (construidas por etl/build_resumenes.py) sin tocar
# el cubo granular en vivo. Solo años con cubo cargado tienen estos datos.
@ttl_cache
def _por_categoria(year: int):
    return q("SELECT nivel, categoria_ppto AS categoria, SUM(pim) pim, "
             "SUM(devengado) devengado, SUM(girado) girado "
             "FROM res_categoria WHERE ano=%s GROUP BY nivel, categoria_ppto "
             "ORDER BY pim DESC", (year,))


@app.get("/api/por-categoria/{year}", tags=["Presupuesto"],
         summary="Gasto por categoría presupuestal × nivel (PP / Acc. Centrales / APNOP)")
def por_categoria(year: int, response: Response):
    """Categoría presupuestal (PROGRAMAS PRESUPUESTALES | ACCIONES CENTRALES | APNOP) por
    nivel de gobierno, desde el resumen del cubo granular. Solo años con cubo cargado."""
    _check_year(year)
    rows = _por_categoria(year)
    if not rows:
        raise HTTPException(404, f"sin resumen de categoría para {year}")
    response.headers["Cache-Control"] = CACHE_YEAR
    return rows


@ttl_cache
def _por_tipo_gasto(year: int):
    return q("SELECT nivel, tipo_gasto AS \"tipoGasto\", SUM(pim) pim, "
             "SUM(devengado) devengado, SUM(girado) girado "
             "FROM res_tipo_gasto WHERE ano=%s GROUP BY nivel, tipo_gasto "
             "ORDER BY pim DESC", (year,))


@app.get("/api/por-tipo-gasto/{year}", tags=["Presupuesto"],
         summary="Gasto por tipo de gasto × nivel (corriente / capital / deuda)")
def por_tipo_gasto(year: int, response: Response):
    """Tipo de gasto (gasto corriente, gasto de capital, servicio de la deuda) por nivel de
    gobierno, desde el resumen del cubo granular. Solo años con cubo cargado."""
    _check_year(year)
    rows = _por_tipo_gasto(year)
    if not rows:
        raise HTTPException(404, f"sin resumen de tipo de gasto para {year}")
    response.headers["Cache-Control"] = CACHE_YEAR
    return rows


@ttl_cache
def _dim_values():
    # Valores distintos para poblar selectores del frontend. Tomamos cada dimensión de la
    # tabla más barata que la contiene (los agregados pequeños, no el cubo granular salvo
    # categoría/tipo que solo viven en los resúmenes y programa).
    funcion = [r["v"] for r in q(
        "SELECT DISTINCT funcion AS v FROM gasto_meta_funcion WHERE funcion IS NOT NULL "
        "AND funcion<>'' ORDER BY 1")]
    fuente = [r["v"] for r in q(
        "SELECT DISTINCT fuente AS v FROM gasto_meta_fuente WHERE fuente IS NOT NULL "
        "AND fuente<>'' ORDER BY 1")]
    nivel = [r["v"] for r in q(
        "SELECT DISTINCT nivel AS v FROM gasto_nivel WHERE nivel IS NOT NULL "
        "AND nivel<>'' ORDER BY 1")]
    depto = q("SELECT DISTINCT ubigeo, departamento AS valor FROM gasto_depto_hist "
              "WHERE departamento IS NOT NULL AND departamento<>'' ORDER BY departamento")
    categoria = [r["v"] for r in q(
        "SELECT DISTINCT categoria_ppto AS v FROM res_categoria WHERE categoria_ppto IS NOT NULL "
        "AND categoria_ppto<>'' ORDER BY 1")]
    tipo_gasto = [r["v"] for r in q(
        "SELECT DISTINCT tipo_gasto AS v FROM res_tipo_gasto WHERE tipo_gasto IS NOT NULL "
        "AND tipo_gasto<>'' ORDER BY 1")]
    programa = q("SELECT DISTINCT programa AS valor FROM gasto_cubo WHERE programa IS NOT NULL "
                 "AND programa<>'' ORDER BY programa")
    gyears = [r["ano"] for r in q("SELECT DISTINCT ano FROM gasto_cubo ORDER BY ano")]
    return {
        "categoria_ppto": categoria,
        "tipo_gasto": tipo_gasto,
        "funcion": funcion,
        "fuente": fuente,
        "nivel": nivel,
        "departamento": [{"ubigeo": r["ubigeo"], "valor": r["valor"]} for r in depto],
        "programa": [{"code": None, "valor": r["valor"]} for r in programa],
        "granularYears": gyears,
    }


@app.get("/api/dim-values", tags=["OLAP"],
         summary="Valores distintos de cada dimensión (para poblar selectores)")
def dim_values(response: Response):
    """Catálogo de valores por dimensión que el frontend usa para armar los selectores del
    cubo: categoría, tipo de gasto, función, fuente, nivel, departamento, programa y los años
    con cubo granular disponible."""
    response.headers["Cache-Control"] = CACHE_META
    return _dim_values()


# Cubo-N: pivote arbitrario sobre el resumen acotado res_cubo_n. dim/by con allow-list
# explícita (se interpolan en el SQL → NUNCA aceptar texto libre). measure idem.
_CUBON_DIMS = {"funcion", "fuente", "nivel", "departamento", "categoria_ppto", "tipo_gasto"}
# El resumen guarda el departamento de destino en la columna departamento_meta.
_CUBON_COL = {"funcion": "funcion", "fuente": "fuente", "nivel": "nivel",
              "departamento": "departamento_meta", "categoria_ppto": "categoria_ppto",
              "tipo_gasto": "tipo_gasto"}
_CUBON_MEASURE = {"pim", "devengado"}


@ttl_cache
def _cubo_n(year: int, dim: str, by: str, measure: str):
    # Defensa en profundidad: la función que construye el SQL revalida antes de interpolar.
    if dim not in _CUBON_DIMS or by not in _CUBON_DIMS or measure not in _CUBON_MEASURE:
        raise HTTPException(400, "parámetros de cubo-n inválidos")
    dcol, bcol = _CUBON_COL[dim], _CUBON_COL[by]
    sql = (f"SELECT {dcol} AS fila, {bcol} AS col, SUM({measure}) v "
           f"FROM res_cubo_n WHERE ano=%s GROUP BY 1,2")
    return q(sql, (year,))


@app.get("/api/cubo-n", tags=["OLAP"],
         summary="Pivote OLAP sobre el cubo acotado (res_cubo_n): N dimensiones cruzadas")
def cubo_n(year: int, response: Response, dim: str = "categoria_ppto",
           by: str = "nivel", measure: str = "pim"):
    """Tabla cruzada en vivo sobre el resumen del cubo granular: `dim` en filas × `by` en
    columnas, midiendo `measure`. dim/by ∈ {funcion, fuente, nivel, departamento,
    categoria_ppto, tipo_gasto}; measure ∈ {pim, devengado}. Devuelve {columnas,
    filas:[{clave, total, valores:{col:val}}]} ordenadas por total desc."""
    _check_year(year)
    if dim not in _CUBON_DIMS or by not in _CUBON_DIMS or measure not in _CUBON_MEASURE:
        raise HTTPException(400, "Parámetros: dim/by ∈ {funcion,fuente,nivel,departamento,"
                                 "categoria_ppto,tipo_gasto}, measure ∈ {pim,devengado}")
    rows = _cubo_n(year, dim, by, measure)
    if not rows:
        raise HTTPException(404, f"sin cubo-n para {year}")
    cols: dict[str, float] = {}
    filas: dict[str, dict] = {}
    for r in rows:
        fila, col, v = r["fila"] or "—", r["col"] or "—", float(r["v"] or 0)
        cols[col] = cols.get(col, 0.0) + v
        f = filas.setdefault(fila, {"clave": fila, "total": 0.0, "valores": {}})
        f["total"] += v
        f["valores"][col] = round(f["valores"].get(col, 0.0) + v, 2)
    columnas = [c for c, _ in sorted(cols.items(), key=lambda kv: -kv[1])]
    filas_ord = sorted(filas.values(), key=lambda f: -f["total"])
    for f in filas_ord:
        f["total"] = round(f["total"], 2)
    response.headers["Cache-Control"] = CACHE_YEAR
    return {"year": year, "dim": dim, "by": by, "measure": measure,
            "columnas": columnas, "filas": filas_ord}


# --- Drill jerárquico encadenado: nacional → nivel → categoría → programa/función →
#     departamento → provincia → distrito → proyecto/actividad ---
# Decide el SIGUIENTE nivel según qué filtros vienen y devuelve sus hijos agregados.
# Niveles 0-4 salen de los AGREGADOS (gasto_nivel, res_categoria, gasto_cubo, gasto_distrito);
# el nivel hoja (proyecto/actividad) toca el cubo granular SOLO por índice (ano, ubigeo).
# TODO parametrizado: ningún valor de usuario se interpola en el SQL.
DRILL_LIMIT = int(os.environ.get("DRILL_LIMIT", "500"))


def _granular_years() -> set[int]:
    """Años con cubo granular cargado (gasto_cubo). Cacheado vía _dim_values()."""
    try:
        return set(_dim_values().get("granularYears") or [])
    except Exception:  # noqa: BLE001
        return set()


@ttl_cache
def _drill_niveles(year: int):
    # Hijos de la raíz = niveles de gobierno (agregado barato, todos los años).
    return q("SELECT nivel AS clave, SUM(pim) pim, SUM(devengado) devengado "
             "FROM gasto_nivel WHERE ano=%s AND nivel IS NOT NULL AND nivel<>'' "
             "GROUP BY nivel ORDER BY 2 DESC LIMIT %s", (year, DRILL_LIMIT))


@ttl_cache
def _drill_categorias(year: int, nivel: str | None):
    where = ["ano=%s", "categoria_ppto IS NOT NULL", "categoria_ppto<>''"]
    params: list = [year]
    if nivel:
        where.append("nivel=%s"); params.append(nivel)
    return q(f"SELECT categoria_ppto AS clave, SUM(pim) pim, SUM(devengado) devengado "
             f"FROM res_categoria WHERE {' AND '.join(where)} "
             f"GROUP BY categoria_ppto ORDER BY 2 DESC LIMIT %s",
             tuple(params) + (DRILL_LIMIT,))


@ttl_cache
def _drill_programas(year: int, nivel: str | None, categoria: str | None):
    # Programas dentro de (nivel, categoría) desde el cubo granular. Solo años granulares.
    where = ["ano=%s", "programa IS NOT NULL", "programa<>''"]
    params: list = [year]
    if nivel:
        where.append("nivel=%s"); params.append(nivel)
    if categoria:
        where.append("categoria_ppto=%s"); params.append(categoria)
    return q(f"SELECT programa AS clave, SUM(pim) pim, SUM(devengado) devengado "
             f"FROM gasto_cubo WHERE {' AND '.join(where)} "
             f"GROUP BY programa ORDER BY 2 DESC LIMIT %s",
             tuple(params) + (DRILL_LIMIT,))


@ttl_cache
def _drill_funciones(year: int, nivel: str | None, categoria: str | None, programa: str | None):
    # Funciones dentro de (nivel, categoría, programa) desde el cubo granular.
    where = ["ano=%s", "funcion IS NOT NULL", "funcion<>''"]
    params: list = [year]
    if nivel:
        where.append("nivel=%s"); params.append(nivel)
    if categoria:
        where.append("categoria_ppto=%s"); params.append(categoria)
    if programa:
        where.append("programa=%s"); params.append(programa)
    return q(f"SELECT funcion AS clave, SUM(pim) pim, SUM(devengado) devengado "
             f"FROM gasto_cubo WHERE {' AND '.join(where)} "
             f"GROUP BY funcion ORDER BY 2 DESC LIMIT %s",
             tuple(params) + (DRILL_LIMIT,))


@ttl_cache
def _drill_departamentos(year: int, nivel: str | None):
    # Departamentos (ejecutora) desde gasto_distrito. Atribución por ejecutora.
    where = ["ano=%s", "departamento IS NOT NULL", "departamento<>''"]
    params: list = [year]
    if nivel:
        where.append("nivel=%s"); params.append(nivel)
    return q(f"SELECT departamento AS clave, MIN(substr(ubigeo,1,2)) AS ubigeo, "
             f"SUM(pim) pim, SUM(devengado) devengado "
             f"FROM gasto_distrito WHERE {' AND '.join(where)} "
             f"GROUP BY departamento ORDER BY 3 DESC LIMIT %s",
             tuple(params) + (DRILL_LIMIT,))


@ttl_cache
def _drill_provincias(year: int, nivel: str | None, departamento: str):
    where = ["ano=%s", "departamento=%s", "provincia IS NOT NULL", "provincia<>''"]
    params: list = [year, departamento]
    if nivel:
        where.append("nivel=%s"); params.append(nivel)
    return q(f"SELECT provincia AS clave, MIN(substr(ubigeo,1,4)) AS ubigeo, "
             f"SUM(pim) pim, SUM(devengado) devengado "
             f"FROM gasto_distrito WHERE {' AND '.join(where)} "
             f"GROUP BY provincia ORDER BY 3 DESC LIMIT %s",
             tuple(params) + (DRILL_LIMIT,))


@ttl_cache
def _drill_distritos(year: int, nivel: str | None, departamento: str, provincia: str):
    where = ["ano=%s", "departamento=%s", "provincia=%s",
             "distrito IS NOT NULL", "distrito<>''"]
    params: list = [year, departamento, provincia]
    if nivel:
        where.append("nivel=%s"); params.append(nivel)
    return q(f"SELECT distrito AS clave, MIN(ubigeo) AS ubigeo, "
             f"SUM(pim) pim, SUM(devengado) devengado "
             f"FROM gasto_distrito WHERE {' AND '.join(where)} "
             f"GROUP BY distrito ORDER BY 3 DESC LIMIT %s",
             tuple(params) + (DRILL_LIMIT,))


@ttl_cache
def _drill_proyectos(year: int, ubigeo: str, nivel: str | None,
                     categoria: str | None, programa: str | None, funcion: str | None):
    # Nivel hoja: proyecto/actividad desde el cubo granular, por índice (ano, ubigeo).
    where = ["ano=%s", "ubigeo=%s"]
    params: list = [year, ubigeo]
    if nivel:
        where.append("nivel=%s"); params.append(nivel)
    if categoria:
        where.append("categoria_ppto=%s"); params.append(categoria)
    if programa:
        where.append("programa=%s"); params.append(programa)
    if funcion:
        where.append("funcion=%s"); params.append(funcion)
    return q(f"SELECT COALESCE(NULLIF(producto_proyecto,''), actividad, '—') AS clave, "
             f"SUM(pim) pim, SUM(devengado) devengado "
             f"FROM gasto_cubo WHERE {' AND '.join(where)} "
             f"GROUP BY 1 ORDER BY 2 DESC LIMIT %s",
             tuple(params) + (DRILL_LIMIT,))


def _drill_items(rows, has_children: bool):
    """Normaliza filas a la forma del contrato (clave, ubigeo?, pim, devengado, hasChildren)."""
    out = []
    for r in rows:
        item = {
            "clave": r.get("clave"),
            "pim": float(r["pim"] or 0),
            "devengado": float(r["devengado"] or 0),
            "hasChildren": has_children,
        }
        if "ubigeo" in r and r.get("ubigeo") is not None:
            item["ubigeo"] = r["ubigeo"]
        out.append(item)
    return out


@app.get("/api/drill", tags=["Territorio"],
         summary="Drill jerárquico encadenado: nivel → categoría → programa/función → "
                 "depto → prov → distrito → proyecto/actividad")
def drill(year: int, response: Response,
          nivel: str | None = None, categoria: str | None = None,
          programa: str | None = None, funcion: str | None = None,
          departamento: str | None = None, provincia: str | None = None,
          distrito: str | None = None):
    """Drill encadenado del presupuesto. Según qué filtros vengan, decide el SIGUIENTE nivel
    y devuelve sus hijos agregados (pim, devengado). La rama territorial es por **ejecutora**
    (gasto_distrito); el nivel hoja (proyecto/actividad) sale del cubo granular por índice
    (ano, ubigeo) y solo existe en años granulares. `distrito` debe ser el **ubigeo** del distrito."""
    _check_year(year)
    granular = year in _granular_years()
    filtros = {k: v for k, v in (
        ("nivel", nivel), ("categoria", categoria), ("programa", programa),
        ("funcion", funcion), ("departamento", departamento),
        ("provincia", provincia), ("distrito", distrito)) if v}
    response.headers["Cache-Control"] = CACHE_YEAR

    def envelope(drill_level, next_dim, items, *, atribucion=None,
                 granular_flag=None, aviso=None):
        body = {
            "year": year, "drillLevel": drill_level, "nextDimension": next_dim,
            "atribucion": atribucion, "granular": granular_flag if granular_flag is not None else granular,
            "filtros": filtros, "items": items,
        }
        if aviso:
            body["aviso"] = aviso
        return body

    # --- Rama territorial (departamento → provincia → distrito → proyecto) ---
    if distrito:
        # Nivel hoja: proyecto/actividad. Requiere cubo granular y el índice (ano, ubigeo).
        if not granular:
            return envelope("proyecto", "proyecto", [], atribucion="ejecutora",
                            granular_flag=False,
                            aviso=f"El detalle de proyecto/actividad solo existe para años "
                                  f"granulares; {year} no tiene cubo cargado.")
        rows = _drill_proyectos(year, distrito, nivel, categoria, programa, funcion)
        return envelope("proyecto", "proyecto", _drill_items(rows, False),
                        atribucion="ejecutora")

    if provincia:
        if not departamento:
            raise HTTPException(400, "provincia requiere también departamento")
        rows = _drill_distritos(year, nivel, departamento, provincia)
        return envelope("distrito", "distrito",
                        _drill_items(rows, granular), atribucion="ejecutora")

    if departamento:
        rows = _drill_provincias(year, nivel, departamento)
        return envelope("provincia", "provincia",
                        _drill_items(rows, True), atribucion="ejecutora")

    # --- Rama presupuestal (nivel → categoría → programa/función) ---
    if funcion:
        # Tras función, el drill continúa por territorio (departamentos ejecutora).
        rows = _drill_departamentos(year, nivel)
        return envelope("departamento", "departamento",
                        _drill_items(rows, True), atribucion="ejecutora")

    if programa:
        # Dentro de un programa → funciones (granular). Si no hay granular, salta a territorio.
        if granular:
            rows = _drill_funciones(year, nivel, categoria, programa)
            if rows:
                return envelope("funcion", "funcion", _drill_items(rows, True))
        rows = _drill_departamentos(year, nivel)
        return envelope("departamento", "departamento",
                        _drill_items(rows, True), atribucion="ejecutora")

    if categoria:
        # Dentro de una categoría → programas (granular). Si no hay granular, avisa.
        if not granular:
            return envelope("programa", "programa", [], granular_flag=False,
                            aviso=f"El desglose por programa requiere cubo granular; "
                                  f"{year} no lo tiene. Filtra por departamento para "
                                  f"continuar el drill territorial.")
        rows = _drill_programas(year, nivel, categoria)
        return envelope("programa", "programa", _drill_items(rows, True))

    if nivel:
        # Tras nivel → categorías (resumen del cubo, solo años granulares).
        if not granular:
            return envelope("categoria", "categoria", [], granular_flag=False,
                            aviso=f"El desglose por categoría presupuestal solo está "
                                  f"disponible para años granulares; {year} no lo tiene. "
                                  f"Filtra por departamento para el drill territorial.")
        rows = _drill_categorias(year, nivel)
        return envelope("categoria", "categoria", _drill_items(rows, True))

    # --- Raíz: sin filtros → niveles de gobierno ---
    rows = _drill_niveles(year)
    return envelope("nivel", "nivel", _drill_items(rows, True))


# --- Ninacha 🔥: asistente IA (proxy a OpenRouter, key oculta en el servidor) ---
NINACHA_SYSTEM = (
    "Eres Ninacha, la asistente del observatorio ciudadano QHAWAY (FIEECS-UNI) sobre el presupuesto "
    "público del Perú (datos reales SIAF-MEF) e indicadores territoriales distritales. Responde SOLO sobre "
    "QHAWAY y presupuesto/territorio del Perú; si te preguntan otra cosa, redirige con amabilidad. "
    "Sé concisa (máx ~5 frases), en español del Perú, cálida y clara. Cita cifras SOLO si están en el "
    "CONTEXTO, con su fecha de corte; nunca inventes datos. Sugiere qué sección revisar (El Niño, "
    "Presupuesto, Pisos Altitudinales, Riesgos, Prosperidad, Cambio Climático, Explorador, Cubo o Metodología). "
    "REGLA El Niño: la «partida FEN» (gasto de emergencia por El Niño, asignado por decreto solo en años "
    "con evento) y el PP 0068 (gestión del riesgo de desastres, programa permanente con presupuesto "
    "todos los años) son cosas distintas: no los sumes ni llames al PP 0068 «presupuesto de El Niño». "
    "Para prevención personal remite a INDECI, SENAMHI y ENFEN."
)


def _mill(v):
    return "s/d" if v is None else f"S/ {float(v) / 1e6:,.0f} M"


@ttl_cache
def _ninacha_contexto_servidor() -> str:
    """Hechos frescos desde la DB para la IA (no dependen de lo que mande el cliente)."""
    import json as _json
    L = []
    try:
        m = meta()
        anio = m.get("latestYear")
        corte = (m.get("cortes") or {}).get(str(anio))
        sn = {r["year"]: r for r in serie_nacional()}
        for a in (anio, anio - 1 if anio else None):
            r = sn.get(a)
            if r:
                L.append(f"Presupuesto público nacional {a}: PIM {_mill(r.get('pim'))}, devengado "
                         f"{_mill(r.get('devengado'))}" + (f" (corte {corte})" if a == anio and corte else "") + ".")
    except Exception:  # noqa: BLE001
        pass
    try:
        for r in q("SELECT ano, pia, pim, devengado FROM gasto_programa WHERE code='0068' "
                   "ORDER BY ano DESC LIMIT 2"):
            av = f", {100 * float(r['devengado']) / float(r['pim']):.1f}% ejecutado" if r.get("pim") and r.get("devengado") else ""
            L.append(f"PP 0068 (gestión del riesgo de desastres, permanente) {r['ano']}: PIA {_mill(r.get('pia'))}, "
                     f"PIM {_mill(r.get('pim'))}, devengado {_mill(r.get('devengado'))}{av}.")
    except Exception:  # noqa: BLE001
        pass
    try:
        txt = _doc("gasto-fen")
        if txt:
            d = _json.loads(txt)
            partes = []
            for r in d.get("resumen", []):
                if r.get("hay_partida"):
                    partes.append(f"{r['year']}: asignado {_mill(r['marco'])}, devengado {_mill(r['devengado'])} "
                                  f"({r.get('avance_pct')}%), {r.get('pct_corriente')}% gasto corriente, "
                                  f"{r.get('n_dispositivos')} dispositivos legales")
                else:
                    partes.append(f"{r['year']}: sin partida FEN")
            L.append(f"Partida FEN (gasto de emergencia por El Niño, MEF, corte {d.get('fecha_corte')}): "
                     + "; ".join(partes) + ".")
    except Exception:  # noqa: BLE001
        pass
    try:
        r = _q_opt("SELECT valor::text AS v FROM nino_estado WHERE clave='ninoActual'")
        if r:
            n = _json.loads(r[0]["v"])
            e = n.get("enfen") or {}
            L.append(f"Estado de El Niño: {n.get('titulo')}, {n.get('estado')}. {e.get('fuente')} "
                     f"({e.get('fecha')}): {e.get('resumen')}")
    except Exception:  # noqa: BLE001
        pass
    return "\n".join(L)


_ninacha_hits: dict[str, deque] = {}


@app.post("/api/ninacha", tags=["IA"], summary="Pregunta a Ninacha (asistente IA del observatorio)")
async def ninacha(payload: dict, request: Request):
    """Ninacha — IA del observatorio. El servidor llama a OpenRouter con la key oculta; el cliente
    solo envía la pregunta y un resumen del contexto de datos. Guardrails + anti-overclaiming."""
    # Límite por IP: la IA consume cuota y ata un worker hasta ~36s → evita abuso.
    _throttle(_ninacha_hits, client_ip(request), 20, 60,
              "Demasiadas preguntas seguidas a Ninacha; espera unos segundos.")
    if not OPENROUTER_KEY:
        raise HTTPException(503, "Ninacha (IA) aún no está configurada en el servidor")
    pregunta = str(payload.get("pregunta") or "").strip()[:1000]
    contexto = str(payload.get("contexto") or "")[:4000]
    if not pregunta:
        raise HTTPException(400, "Falta la pregunta")
    body = {
        "messages": [
            {"role": "system", "content": NINACHA_SYSTEM + "\n\nCONTEXTO DE DATOS (servidor, al día):\n"
             + _ninacha_contexto_servidor() + "\n\nCONTEXTO DE LA PÁGINA:\n" + contexto},
            {"role": "user", "content": pregunta},
        ],
        "temperature": 0.3,
        "max_tokens": 500,
    }
    headers = {
        "Authorization": f"Bearer {OPENROUTER_KEY}",
        "Content-Type": "application/json",
        "HTTP-Referer": "https://unimauro.github.io/qhaway-dashboard/",
        "X-Title": "QHAWAY Ninacha",
    }
    last = "sin respuesta"
    async with httpx.AsyncClient(timeout=OR_TIMEOUT) as client:
        for model in OR_FALLBACKS:  # prueba modelos gratis en orden hasta que uno responda
            body["model"] = model
            try:
                r = await client.post("https://openrouter.ai/api/v1/chat/completions",
                                      json=body, headers=headers)
            except httpx.HTTPError as e:
                last = f"conexión {type(e).__name__}"
                continue
            if r.status_code == 200:
                texto = (r.json().get("choices", [{}])[0].get("message", {}).get("content") or "").strip()
                if texto:
                    return {"texto": texto, "modelo": model}
                last = "respuesta vacía"
                continue
            last = f"OpenRouter {r.status_code}"  # 429/404 → siguiente modelo
    raise HTTPException(502, f"IA no disponible ahora ({last}). Intenta en un momento.")


# --- Throttle por IP dedicado y reutilizable (para recursos sensibles: buzón, IA) ---
def _throttle(store: dict, ip: str, max_n: int, window: int, msg: str):
    now = time.time()
    dq = store.setdefault(ip, deque())
    while dq and dq[0] < now - window:
        dq.popleft()
    if not dq:
        del store[ip]
        dq = store.setdefault(ip, deque())
    if len(dq) >= max_n:
        raise HTTPException(429, msg)
    dq.append(now)


# --- Buzón de contacto: el formulario del dashboard envía un correo al observatorio ---
_contact_hits: dict[str, deque] = {}
_contactos_ready = False


def _save_contacto(nombre: str, correo: str, asunto: str, mensaje: str, ip: str):
    """Guarda CADA mensaje en PostgreSQL (volumen persistente) para que NO se pierda
    aunque el correo falle o se borre. Best-effort: si la BD falla, no rompe el envío."""
    global _contactos_ready
    try:
        with psycopg.connect(DB) as conn:
            with conn.cursor() as cur:
                if not _contactos_ready:
                    cur.execute(
                        "CREATE TABLE IF NOT EXISTS contactos ("
                        "id bigserial PRIMARY KEY, ts timestamptz DEFAULT now(), "
                        "nombre text, email text, asunto text, mensaje text, ip text)")
                    _contactos_ready = True
                cur.execute(
                    "INSERT INTO contactos (nombre, email, asunto, mensaje, ip) "
                    "VALUES (%s, %s, %s, %s, %s)", (nombre, correo, asunto, mensaje, ip))
            conn.commit()
        return True
    except Exception:  # noqa: BLE001
        return False


def _contact_throttle(ip: str):
    _throttle(_contact_hits, ip, CONTACT_MAX, CONTACT_WINDOW,
              "Has enviado varios mensajes; espera un momento antes de escribir otro.")


@app.post("/api/contacto", tags=["Sistema"], summary="Buzón de contacto (envía un correo al observatorio)")
def contacto(payload: dict, request: Request):
    ip = client_ip(request)
    # Límite estricto y dedicado por IP (independiente del general): anti-mailbomb.
    _contact_throttle(ip)
    # Honeypot: campo oculto que un humano deja vacío; si viene lleno = bot → fingimos
    # éxito y NO enviamos nada.
    if str(payload.get("website") or "").strip():
        return {"ok": True}
    # Sanitizamos los campos que van a CABECERAS (sin CR/LF → sin inyección de cabeceras).
    nombre = _hdr(str(payload.get("nombre") or ""))[:120]
    correo = _hdr(str(payload.get("email") or ""))[:160]
    asunto = _hdr(str(payload.get("asunto") or "Mensaje desde QHAWAY"))[:160]
    mensaje = str(payload.get("mensaje") or "").strip()[:5000]  # cuerpo: saltos de línea OK
    if not nombre or not mensaje:
        raise HTTPException(400, "Faltan el nombre o el mensaje")
    if not _EMAIL_RE.match(correo):
        raise HTTPException(400, "Correo electrónico inválido")
    # Política estricta (RFC-5322) + Address(): valida el addr-spec y serializa seguro.
    msg = EmailMessage(policy=EMAIL_POLICY)
    msg["Subject"] = f"[QHAWAY] {asunto}"
    msg["From"] = Address("QHAWAY · Contacto", addr_spec=SMTP_FROM)
    msg["To"] = CONTACTO_TO
    if CONTACTO_CC:
        msg["Cc"] = CONTACTO_CC
    try:
        msg["Reply-To"] = Address(nombre, addr_spec=correo)
    except (ValueError, IndexError):
        raise HTTPException(400, "Correo electrónico inválido")
    msg.set_content(
        "Nuevo mensaje desde el buzón de QHAWAY (qhaway.org)\n\n"
        f"Nombre:  {nombre}\nCorreo:  {correo}\nAsunto:  {asunto}\n\nMensaje:\n{mensaje}\n"
    )
    # 1) PERSISTIR primero (no se pierde aunque el correo falle), 2) enviar a destino + copia.
    _save_contacto(nombre, correo, asunto, mensaje, ip)
    # Envelope: destino + copia + archivo (BCC al buzón del portal, sin cabecera visible).
    destinos = [CONTACTO_TO] + [a for a in (CONTACTO_CC, CONTACTO_ARCHIVE) if a]
    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=15) as s:
            # STARTTLS con contexto sin verificación: es una conexión interna
            # contenedor→host por el bridge de Docker, el cert no coincide con la IP.
            s.starttls(context=ssl._create_unverified_context())
            if SMTP_USER:
                s.login(SMTP_USER, SMTP_PASS)
            s.send_message(msg, from_addr=SMTP_FROM, to_addrs=destinos)
    except Exception:  # noqa: BLE001
        # No revelar la causa interna (auth/conexión/timeout) al cliente. El mensaje
        # ya quedó guardado en la BD, así que no se pierde.
        raise HTTPException(502, "No se pudo enviar el mensaje ahora. Intenta más tarde.")
    return {"ok": True}


@app.get("/api/contactos", include_in_schema=False)
def listar_contactos(request: Request, token: str = "", limit: int = 100):
    """Lectura PRIVADA de los mensajes guardados (respaldo por si un correo se pierde).
    Requiere el token (header X-Contactos-Token o ?token=). Sin token configurado → 404."""
    sent = request.headers.get("x-contactos-token", "") or token
    if not CONTACTOS_TOKEN or sent != CONTACTOS_TOKEN:
        raise HTTPException(404, "no encontrado")  # no revelar que existe
    limit = max(1, min(int(limit), 500))
    return q("SELECT id, ts, nombre, email, asunto, mensaje, ip "
             "FROM contactos ORDER BY id DESC LIMIT %s", (limit,))
