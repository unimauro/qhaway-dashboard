import { useState } from 'react'
import { Card, CardHeader, HelpTip, KPI, Pill, Select } from './ui'
import { Chart } from './Chart'
import { pct, solesCompact } from '../lib/format'
import { fechaCorta } from './ElNinoTipos'

/* Partida FEN: gasto de emergencia asignado por decreto SOLO en los años con El Niño
 * (MEF, dataset «Ejecución del Gasto de Emergencias - FEN»). Es distinta del PP 0068
 * (gestión del riesgo permanente, con presupuesto todos los años): no se suman. */

export interface ResumenFEN {
  year: number
  hay_partida: boolean
  marco: number
  devengado: number
  certificado?: number
  avance_pct?: number
  corriente_marco?: number
  capital_marco?: number
  corriente_devengado?: number
  capital_devengado?: number
  pct_corriente?: number
  pct_actividades?: number
  pct_en_pp0068?: number
  pct_gn?: number
  n_dispositivos?: number
  primer_dispositivo?: string | null
  ultimo_dispositivo?: string | null
  nota?: string | null
}

export interface DispositivoFEN {
  year: number
  dispositivo: string
  descripcion: string
  fecha: string | null
  marco: number
  devengado: number
}

export interface GastoFEN {
  fecha_corte?: string | null
  fuente?: { dataset: string; portal: string; institucion?: string }
  resumen: ResumenFEN[]
  dispositivos: DispositivoFEN[]
}

type Tooltip = { axisValue: string; seriesName: string; value: number | null; marker: string }[]

export default function ElNinoPartidaFEN({ fen }: { fen: GastoFEN | null }) {
  const conPartida = fen?.resumen.filter((r) => r.hay_partida) ?? []
  const ultimo = conPartida[conPartida.length - 1]
  const [anioDisp, setAnioDisp] = useState<number | undefined>(undefined)
  if (!fen || !ultimo) return null

  const res = [...fen.resumen].sort((a, b) => a.year - b.year)
  const anioSel = anioDisp ?? ultimo.year
  const disp = fen.dispositivos.filter((d) => d.year === anioSel).slice(0, 8)
  const enCurso = fen.fecha_corte?.startsWith(String(ultimo.year))

  const option = {
    grid: { left: 8, right: 16, top: 40, bottom: 8, containLabel: true },
    legend: { top: 0, left: 0 },
    tooltip: {
      trigger: 'axis',
      formatter: (ps: Tooltip) => {
        const r = res.find((x) => String(x.year) === ps[0]?.axisValue)
        if (!r?.hay_partida) return `<b>${ps[0]?.axisValue}</b><br>Sin partida FEN${r?.nota ? `<br><span style="opacity:.75">${r.nota}</span>` : ''}`
        return `<b>${r.year}</b>${r.year === ultimo.year && enCurso && fen.fecha_corte ? ` (corte ${fechaCorta(fen.fecha_corte)})` : ''}<br>` +
          ps.filter((p) => p.value != null).map((p) => `${p.marker}${p.seriesName}: ${solesCompact(p.value)}`).join('<br>') +
          `<br>Asignado total: ${solesCompact(r.marco)} · ejecutado ${r.avance_pct ?? 0}%` +
          `<br>${r.n_dispositivos} dispositivos legales · ${r.pct_en_pp0068 ?? 0}% dentro del PP 0068`
      },
    },
    xAxis: { type: 'category', data: res.map((r) => String(r.year)) },
    yAxis: { type: 'value', axisLabel: { formatter: (v: number) => `${(v / 1e9).toFixed(1)} mil M` } },
    series: [
      {
        name: 'Gasto corriente (asignado)', type: 'bar', stack: 'm', barMaxWidth: 34,
        data: res.map((r) => (r.hay_partida ? r.corriente_marco ?? null : null)),
        itemStyle: { color: '#f97316' },
      },
      {
        name: 'Gasto de capital (asignado)', type: 'bar', stack: 'm', barMaxWidth: 34,
        data: res.map((r) => (r.hay_partida ? r.capital_marco ?? null : null)),
        itemStyle: { color: '#0ea5e9', borderRadius: [4, 4, 0, 0] },
      },
      {
        // marca «sin partida» en los años sin recursos FEN
        name: 'Sin partida', type: 'bar', stack: 'm', barMaxWidth: 34, legendHoverLink: false,
        data: res.map((r) => (r.hay_partida ? null : 0)),
        label: { show: true, position: 'top', formatter: 'sin partida', color: '#94a3b8', fontSize: 10 },
        itemStyle: { color: 'transparent' }, tooltip: { show: false },
      },
      {
        name: 'Devengado', type: 'line', symbolSize: 7, connectNulls: false,
        data: res.map((r) => (r.hay_partida ? r.devengado : null)),
        lineStyle: { width: 3, color: '#14b8a6' }, itemStyle: { color: '#14b8a6' },
      },
    ],
  }

  return (
    <Card>
      <CardHeader
        title={`Partida FEN: gasto de emergencia por El Niño, ${res[0].year}–${res[res.length - 1].year}`}
        subtitle="Recursos asignados por decreto solo en los años con evento · no es el PP 0068"
        help={
          <HelpTip>
            El MEF identifica el gasto «El Niño» como una partida de emergencia propia: se asigna por
            decretos de urgencia, créditos suplementarios o artículos de la Ley de Presupuesto, y solo
            existe los años con evento (2023-24 y 2026-27). En 2021, 2022 y 2025 no hubo partida. No hay que
            mezclarla con el PP 0068 (gestión del riesgo de desastres), que tiene presupuesto todos los
            años: solo una parte de la partida FEN se ejecuta dentro del PP 0068. «Asignado» es el marco
            que fija cada dispositivo legal; «devengado», lo ejecutado.
          </HelpTip>
        }
        right={fen.fecha_corte ? <Pill tone="neutral">corte {fechaCorta(fen.fecha_corte)}</Pill> : undefined}
      />
      <div className="space-y-4 px-4 pb-4">
        <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
          <KPI label={`Asignado FEN ${ultimo.year}`} value={solesCompact(ultimo.marco)} sub={`${ultimo.n_dispositivos} dispositivos legales desde ${fechaCorta(ultimo.primer_dispositivo)}`} accent />
          <KPI label="Ejecutado (devengado)" value={pct((ultimo.avance_pct ?? 0) / 100)} sub={solesCompact(ultimo.devengado)} />
          <KPI label="Gasto corriente" value={pct((ultimo.pct_corriente ?? 0) / 100)} sub={`${pct((ultimo.pct_actividades ?? 0) / 100)} son actividades, no proyectos`} />
          <KPI label="Gobierno nacional" value={pct((ultimo.pct_gn ?? 0) / 100)} sub={`solo ${pct((ultimo.pct_en_pp0068 ?? 0) / 100)} va por el PP 0068`} />
        </div>

        <Chart option={option} height={300} exportName="el-nino-partida-fen" />

        <div className="rounded-xl bg-amber-50 px-4 py-3 text-sm text-amber-900 dark:bg-amber-900/25 dark:text-amber-100">
          <b>Lectura:</b> es dinero de <b>respuesta</b>, no de prevención: entre {Math.round(Math.min(...conPartida.map((r) => r.pct_corriente ?? 0)))}% y{' '}
          {Math.round(Math.max(...conPartida.map((r) => r.pct_corriente ?? 0)))}% es gasto corriente, y casi todo son actividades de
          emergencia, no obras. Llega cuando el evento ya empezó (en {ultimo.year}, el primer decreto es del {fechaCorta(ultimo.primer_dispositivo)}) y
          lo ejecuta sobre todo el gobierno nacional.
        </div>

        <div>
          <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
            <h4 className="text-xs font-semibold uppercase tracking-wide text-ink-400">Principales dispositivos legales</h4>
            <Select
              label="Año"
              value={anioSel}
              onChange={(v) => setAnioDisp(Number(v))}
              options={conPartida.map((r) => ({ value: r.year, label: String(r.year) }))}
            />
          </div>
          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead>
                <tr className="border-b border-ink-200 text-left text-xs text-ink-400 dark:border-ink-800">
                  <th className="py-1.5 pr-3">Dispositivo</th>
                  <th className="py-1.5 pr-3">Fecha</th>
                  <th className="py-1.5 pr-3 text-right">Asignado</th>
                  <th className="py-1.5 text-right">Ejecutado</th>
                </tr>
              </thead>
              <tbody>
                {disp.map((d) => (
                  <tr key={d.dispositivo} className="border-b border-ink-100 align-top dark:border-ink-800/60">
                    <td className="py-1.5 pr-3">
                      <b>{d.dispositivo}</b>
                      <div className="line-clamp-2 text-xs text-ink-400" title={d.descripcion}>{d.descripcion}</div>
                    </td>
                    <td className="whitespace-nowrap py-1.5 pr-3 text-xs">{fechaCorta(d.fecha)}</td>
                    <td className="py-1.5 pr-3 text-right tabular-nums">{solesCompact(d.marco)}</td>
                    <td className="py-1.5 text-right tabular-nums">{d.marco ? pct(d.devengado / d.marco) : '—'}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>

        <p className="text-xs text-ink-400">
          Fuente: {fen.fuente?.institucion ?? 'MEF'},{' '}
          <a href={fen.fuente?.portal} target="_blank" rel="noopener noreferrer" className="underline">
            {fen.fuente?.dataset ?? 'Ejecución del Gasto de Emergencias - FEN'} ↗
          </a>
          . Departamento = destino META; el gasto nacional sin asignar figura en Lima.
        </p>
      </div>
    </Card>
  )
}
