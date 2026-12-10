#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Partida FEN: gasto de emergencia por el Fenómeno El Niño (MEF, datos abiertos).

Por qué existe este archivo: el PP 0068 («Reducción de vulnerabilidad y atención de emergencias
por desastres») es gestión del riesgo PERMANENTE: tiene presupuesto todos los años. El gasto
«El Niño» propiamente dicho es otra cosa: recursos de emergencia que se asignan por decreto
(D.U., D.S. de crédito suplementario, artículos de la Ley de Presupuesto) solo los años en que
hay un evento. El MEF los publica en el dataset «Ejecución del Gasto de Emergencias - FEN»:

    https://datosabiertos.mef.gob.pe  →  ejecucion-del-gasto-de-emergencias-fen
    archivos {año}-Gasto-Emergencias-FEN.csv  (2023, 2024, 2025 [vacío], 2026)

No se suma ni se mezcla con el PP 0068: solo una parte de la partida FEN se ejecuta dentro del
PP 0068 (18% en 2023, 43% en 2024, 49% en 2026); el resto va por «Asignaciones que no resultan en
productos» (9002), Defensa, Transportes, Salud, etc.

Salida: public/data/gasto-fen.json
  resumen[]        un registro por año (incluye los años SIN partida, con marco 0 y la razón)
  filas[]          agregado por año × nivel × pliego × dispositivo legal × programa ×
                   tipo (actividad/proyecto) × categoría (corriente/capital) × departamento META
  dispositivos[]   año × dispositivo legal (con su descripción y fecha de publicación)

Uso:  python server/loader/build_fen.py                 # descarga del MEF
      python server/loader/build_fen.py --raw DIR       # usa CSV ya descargados en DIR
"""
import csv
import io
import json
import os
import sys
import urllib.request
from collections import defaultdict
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime

# Por defecto escribe en public/data del repo; en el VPS, refresh.sh pasa FEN_OUT=/data/gasto-fen.json.
R = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
OUT = os.environ.get("FEN_OUT") or os.path.join(R, "public", "data", "gasto-fen.json")
DATASET = "ejecucion-del-gasto-de-emergencias-fen"
DETALLE = "https://datosabiertos.mef.gob.pe/Rest/PortalWebDatasetDetalle/v1.0/getDatasetDetalle"
PORTAL = f"https://datosabiertos.mef.gob.pe/dataset/{DATASET}"
UA = {"User-Agent": "Mozilla/5.0 (QHAWAY ETL)", "Content-Type": "application/json"}

# Años sin partida FEN y por qué (no hay archivo, o el MEF lo publica vacío).
SIN_PARTIDA = {
    2021: "Sin evento El Niño: no hubo partida de emergencia FEN (el dataset del MEF empieza en 2023).",
    2022: "Sin evento El Niño: no hubo partida de emergencia FEN (el dataset del MEF empieza en 2023).",
    2025: "El MEF publica el archivo 2025 vacío: no se asignaron recursos FEN ese año.",
}
PP0068 = "0068"


def http(url, data=None):
    req = urllib.request.Request(url, data=data, headers=UA)
    return urllib.request.urlopen(req, timeout=300)


def recursos():
    body = json.dumps({"dataset": DATASET}).encode()
    d = json.load(http(DETALLE, body))
    out = []
    for r in d.get("resources", []):
        t = r.get("resource_title", "")
        if t[:4].isdigit() and "Gasto-Emergencias-FEN" in t:
            out.append((int(t[:4]), r["resource_url"]))
    return sorted(out)


def leer_csv(anio, url, raw):
    if raw:
        p = os.path.join(raw, f"{anio}-Gasto-Emergencias-FEN.csv")
        with open(p, encoding="utf-8", errors="replace") as fh:
            txt = fh.read()
        mod = datetime.fromtimestamp(os.path.getmtime(p), timezone.utc)
    else:
        resp = http(url)
        txt = resp.read().decode("utf-8", errors="replace")
        lm = resp.headers.get("Last-Modified")
        mod = parsedate_to_datetime(lm) if lm else datetime.now(timezone.utc)
    return list(csv.DictReader(io.StringIO(txt))), mod.date().isoformat()


def num(v):
    try:
        return float(v or 0)
    except ValueError:
        return 0.0


def fecha(v):
    try:
        return datetime.strptime(v.strip(), "%d/%m/%Y").date().isoformat()
    except ValueError:
        return None


def main():
    raw = sys.argv[sys.argv.index("--raw") + 1] if "--raw" in sys.argv else None
    lista = recursos()
    if not lista:
        sys.exit("ERROR: el portal no devolvió archivos del dataset FEN")
    resumen, filas, dispositivos, archivos = [], [], [], []
    anios_archivo = set()

    for anio, url in lista:
        rows, modificado = leer_csv(anio, url, raw)
        anios_archivo.add(anio)
        archivos.append({"year": anio, "url": url, "filas": len(rows), "modificado": modificado})
        if not rows:
            continue
        agg = defaultdict(lambda: [0.0, 0.0, 0.0])
        disp = defaultdict(lambda: {"marco": 0.0, "devengado": 0.0, "fechas": set(), "desc": ""})
        tot = defaultdict(float)
        for r in rows:
            m, c, d = num(r["MARCO_PRESUPUESTAL"]), num(r["MONTO_CERTIFICADO"]), num(r["MONTO_DEVENGADO"])
            corriente = r["CATEGORIA_GASTO"].strip() == "5"
            proyecto = r["TIPO_ACT_PROY"].strip() == "2"
            k = (r["NIVEL_GOBIERNO_NOMBRE"].strip(), r["PLIEGO_NOMBRE"].strip() or r["EJECUTORA_NOMBRE"].strip(),
                 r["DISPOSITIVO_LEGAL_NOMBRE"].strip(), r["PROGRAMA_PPTO"].strip(), r["PROGRAMA_PPTO_NOMBRE"].strip(),
                 "proyecto" if proyecto else "actividad", "corriente" if corriente else "capital",
                 r["DEPARTAMENTO_META"].strip(), r["DEPARTAMENTO_META_NOMBRE"].strip())
            a = agg[k]
            a[0] += m; a[1] += c; a[2] += d
            ds = disp[r["DISPOSITIVO_LEGAL_NOMBRE"].strip()]
            ds["marco"] += m; ds["devengado"] += d; ds["desc"] = r["DISPOSITIVO_LEGAL_DESCRIPCION"].strip()
            f = fecha(r["FECHA_PUBLICACION"])
            if f:
                ds["fechas"].add(f)
            tot["marco"] += m; tot["certificado"] += c; tot["devengado"] += d
            tot["corriente_marco" if corriente else "capital_marco"] += m
            tot["corriente_devengado" if corriente else "capital_devengado"] += d
            tot["proyecto_marco" if proyecto else "actividad_marco"] += m
            if r["PROGRAMA_PPTO"].strip() == PP0068:
                tot["pp0068_marco"] += m; tot["pp0068_devengado"] += d
            tot["nivel_" + {"E": "gn", "R": "gr", "M": "gl"}.get(r["NIVEL_GOBIERNO"].strip(), "otro")] += m

        fechas = sorted(f for ds in disp.values() for f in ds["fechas"])
        M = tot["marco"] or 1
        resumen.append({
            "year": anio, "hay_partida": True,
            "marco": round(tot["marco"], 2), "certificado": round(tot["certificado"], 2),
            "devengado": round(tot["devengado"], 2), "avance_pct": round(100 * tot["devengado"] / M, 1),
            "corriente_marco": round(tot["corriente_marco"], 2), "capital_marco": round(tot["capital_marco"], 2),
            "corriente_devengado": round(tot["corriente_devengado"], 2),
            "capital_devengado": round(tot["capital_devengado"], 2),
            "pct_corriente": round(100 * tot["corriente_marco"] / M, 1),
            "pct_actividades": round(100 * tot["actividad_marco"] / M, 1),
            "pp0068_marco": round(tot["pp0068_marco"], 2), "pct_en_pp0068": round(100 * tot["pp0068_marco"] / M, 1),
            "gn_marco": round(tot["nivel_gn"], 2), "gr_marco": round(tot["nivel_gr"], 2), "gl_marco": round(tot["nivel_gl"], 2),
            "pct_gn": round(100 * tot["nivel_gn"] / M, 1),
            "n_dispositivos": len(disp), "primer_dispositivo": fechas[0] if fechas else None,
            "ultimo_dispositivo": fechas[-1] if fechas else None, "fecha_corte": modificado,
            "nota": None,
        })
        for k, (m, c, d) in sorted(agg.items(), key=lambda x: -x[1][0]):
            filas.append({"year": anio, "nivel": k[0], "pliego": k[1], "dispositivo": k[2], "programa": k[3],
                          "programa_nombre": k[4], "tipo": k[5], "categoria": k[6], "ubigeo_dep": k[7],
                          "departamento": k[8], "marco": round(m, 2), "certificado": round(c, 2),
                          "devengado": round(d, 2)})
        for nombre, ds in sorted(disp.items(), key=lambda x: -x[1]["marco"]):
            dispositivos.append({"year": anio, "dispositivo": nombre, "descripcion": ds["desc"],
                                 "fecha": min(ds["fechas"]) if ds["fechas"] else None,
                                 "marco": round(ds["marco"], 2), "devengado": round(ds["devengado"], 2)})

    for anio, nota in SIN_PARTIDA.items():
        if not any(r["year"] == anio for r in resumen):
            resumen.append({"year": anio, "hay_partida": False, "marco": 0, "devengado": 0, "nota": nota})
    resumen.sort(key=lambda r: r["year"])

    corte = max((a["modificado"] for a in archivos if a["filas"]), default=None)
    doc = {
        "_doc": ("Partida FEN: gasto de emergencia asignado por el Fenómeno El Niño (MEF, dataset "
                 "«Ejecución del Gasto de Emergencias - FEN»). Es distinta del PP 0068, que es gestión "
                 "del riesgo permanente: no sumar ambas. 'marco' = marco presupuestal asignado por el "
                 "dispositivo legal; 'devengado' = ejecución. Departamento = destino META (el gasto "
                 "nacional sin asignar figura en Lima)."),
        "fuente": {"dataset": "Ejecución del Gasto de Emergencias - FEN", "portal": PORTAL,
                   "institucion": "MEF, datos abiertos"},
        "fecha_corte": corte,
        "generado": date.today().isoformat(),
        "archivos": archivos,
        "resumen": resumen,
        "dispositivos": dispositivos,
        "filas": filas,
    }
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, ensure_ascii=False, separators=(",", ":"))
    for r in resumen:
        if r["hay_partida"]:
            print(f"  {r['year']}: marco S/ {r['marco']/1e6:,.1f} M · devengado {r['devengado']/1e6:,.1f} M "
                  f"({r['avance_pct']}%) · corriente {r['pct_corriente']}% · en PP0068 {r['pct_en_pp0068']}% "
                  f"· GN {r['pct_gn']}% · {r['n_dispositivos']} dispositivos")
        else:
            print(f"  {r['year']}: sin partida FEN")
    print(f"OK {OUT} · {len(filas)} filas · corte {corte}")


if __name__ == "__main__":
    main()
