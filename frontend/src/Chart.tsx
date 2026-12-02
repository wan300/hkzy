import { useEffect, useRef, useState } from 'react'
import * as echarts from 'echarts/core'
import { BarChart, LineChart, PieChart } from 'echarts/charts'
import {
  DataZoomComponent,
  GridComponent,
  LegendComponent,
  MarkLineComponent,
  TooltipComponent,
} from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'
import type { Answer, ChartKind } from './types'
import { fmt, isAmount, isAttainment, isRate, isYear, label } from './shared'

echarts.use([
  BarChart,
  LineChart,
  PieChart,
  DataZoomComponent,
  GridComponent,
  LegendComponent,
  MarkLineComponent,
  TooltipComponent,
  CanvasRenderer,
])
const unit = (column: string) =>
  isRate(column)
    ? '%'
    : isAmount(column)
      ? '万元'
      : /台套|数量|项目数/.test(column)
        ? '数量'
        : label(column)

export default function Chart({
  a,
  onFocus,
}: {
  a: Answer
  onFocus?: (v: string) => void
}) {
  const [requested, setKind] = useState<ChartKind>(a.chart)
  const [chosen, choose] = useState('')
  const ref = useRef<HTMLDivElement>(null)
  const numeric = a.stats.map((s) => s.column).filter((c) => !isYear(c))
  const detailed =
    a.rows.length > 50 &&
    a.columns.filter((c) => !numeric.includes(c) && !isYear(c)).length > 2
  const overview = !!a.cards?.length
  const combined = numeric.filter((c) => !overview || !/缺口|差距/.test(c))
  const compatible = new Set(combined.map(unit)).size <= 2
  const metric = numeric.includes(chosen)
    ? chosen
    : numeric.find((c) => /收入/.test(c)) || numeric[0]
  const metricIndex = a.columns.indexOf(metric)
  const pieAllowed =
    metricIndex >= 0 &&
    (!isRate(metric) || /占比/.test(metric)) &&
    a.rows.some((r) => Number(r[metricIndex]) > 0) &&
    a.rows.every((r) => r[metricIndex] != null && Number(r[metricIndex]) >= 0)
  const kind = requested === 'pie' && !pieAllowed ? 'bar' : requested
  const focusRef = useRef(onFocus)
  focusRef.current = onFocus
  useEffect(() => {
    if (detailed || !ref.current || !numeric.length || a.rows.length < 2) return
    const chart = echarts.init(ref.current)
    const metrics =
      chosen || !compatible || kind === 'pie' ? [metric] : combined
    const indices = metrics.map((c) => a.columns.indexOf(c))
    const rate = metrics.find(isAttainment)
    const rows =
      overview && rate
        ? [...a.rows].sort(
            (l, r) =>
              Number(r[a.columns.indexOf(rate)]) -
              Number(l[a.columns.indexOf(rate)]),
          )
        : a.rows
    const dimensions = a.columns
      .map((_, i) => i)
      .filter(
        (i) =>
          !numeric.includes(a.columns[i]) &&
          !rows.every((row) => row[i] === rows[0][i]),
      )
    const time = dimensions.find((i) => /月份|季度/.test(a.columns[i]))
    const x = time ?? dimensions[dimensions.length - 1]
    const groups = dimensions.filter((i) => i !== x)
    const axisLabels = [
      ...new Set(rows.map((r, i) => String(x === undefined ? i + 1 : r[x]))),
    ]
    if (time !== undefined) axisLabels.sort((l, r) => Number(l) - Number(r))
    const axisIndex = new Map(axisLabels.map((v, i) => [v, i]))
    const axisUnits = [...new Set(metrics.map(unit))]
    const horizontal = kind === 'horizontal'
    const series = new Map<
      string,
      {
        name: string
        type: string
        data: (string | number | null)[]
        rows: Map<number, number>
        [k: string]: unknown
      }
    >()
    rows.forEach((row, ri) => {
      const ci = axisIndex.get(String(x === undefined ? ri + 1 : row[x]))!
      for (const i of indices) {
        const col = a.columns[i]
        const group = [...groups.map((j) => String(row[j])), label(col)].join(
          ' · ',
        )
        if (!series.has(group))
          series.set(group, {
            name: group,
            type:
              kind === 'line' || (axisUnits.length > 1 && isRate(col))
                ? 'line'
                : 'bar',
            [horizontal ? 'xAxisIndex' : 'yAxisIndex']: axisUnits.indexOf(
              unit(col),
            ),
            data: Array(axisLabels.length).fill(null),
            rows: new Map(),
            ...(isAttainment(col)
              ? {
                  markLine: {
                    symbol: 'none',
                    label: { formatter: '100% 达标' },
                    data: [horizontal ? { xAxis: 100 } : { yAxis: 100 }],
                  },
                }
              : {}),
          })
        const current = series.get(group)!
        current.data[ci] = row[i]
        current.rows.set(ci, ri)
      }
    })
    const axes = axisUnits.map((name) => ({
      type: 'value',
      name,
      axisLabel: { formatter: name === '%' ? '{value}%' : '{value}' },
    }))
    const category = {
      type: 'category',
      data: axisLabels,
      inverse: horizontal && overview,
      axisLabel: {
        hideOverlap: true,
        rotate: horizontal ? 0 : axisLabels.length > 8 ? 36 : 0,
      },
    }
    const seriesList = [...series.values()]
    const paint = () => {
      const count = ref.current!.clientWidth < 550 ? 7 : 28
      const zoom = axisLabels.length > count
      chart.setOption(
        {
          tooltip: {
            trigger: kind === 'pie' ? 'item' : 'axis',
            renderMode: 'richText',
          },
          legend: { type: 'scroll', bottom: 0 },
          ...(kind === 'pie'
            ? {
                series: [
                  {
                    type: 'pie',
                    radius: ['30%', '60%'],
                    data: rows.map((r, i) => ({
                      name:
                        dimensions.map((j) => r[j]).join(' · ') ||
                        String(i + 1),
                      value: r[metricIndex],
                    })),
                  },
                ],
              }
            : {
                grid: {
                  top: 40,
                  bottom: zoom ? 96 : 74,
                  left: horizontal ? 100 : 72,
                  right: axes.length > 1 ? 64 : 25,
                },
                xAxis: horizontal ? axes : category,
                yAxis: horizontal ? category : axes,
                dataZoom: zoom
                  ? [
                      {
                        type: 'slider',
                        [horizontal ? 'yAxisIndex' : 'xAxisIndex']: 0,
                        startValue: 0,
                        endValue: count - 1,
                        bottom: 32,
                      },
                    ]
                  : [],
                series: seriesList.map(({ rows: _, ...s }) => s),
              }),
        },
        true,
      )
    }
    paint()
    chart.on('click', (ev) => {
      const index =
        kind === 'pie'
          ? ev.dataIndex
          : series.get(ev.seriesName || '')?.rows.get(ev.dataIndex)
      const field = a.columns.findIndex((c) => /经营单元|行业|产品线/.test(c))
      if (index !== undefined && field >= 0 && rows[index][field])
        focusRef.current?.(String(rows[index][field]))
    })
    let width = ref.current.clientWidth
    const obs = new ResizeObserver(() => {
      chart.resize()
      if (ref.current && width !== ref.current.clientWidth) {
        width = ref.current.clientWidth
        paint()
      }
    })
    obs.observe(ref.current)
    return () => {
      obs.disconnect()
      chart.dispose()
    }
  }, [a, kind, chosen, metric, compatible])
  if (detailed)
    return <p>明细含多个标识字段，可按经营单元、月份或产品线汇总后绘图。</p>
  if (!a.rows.length || !numeric.length)
    return <p>当前结果没有可绘制的数值。</p>
  if (a.rows.length === 1)
    return (
      <div className="kpis">
        {a.stats.map((s) => (
          <div key={s.column}>
            <small>{label(s.column)}</small>
            <strong>{fmt(s.total, s.column)}</strong>
          </div>
        ))}
      </div>
    )
  function download() {
    const chart = ref.current && echarts.getInstanceByDom(ref.current)
    if (!chart) return
    const link = document.createElement('a')
    link.href = chart.getDataURL({
      type: 'png',
      pixelRatio: 2,
      backgroundColor: '#fff',
    })
    link.download = (a.title || '查询图表').slice(0, 42) + '.png'
    link.click()
  }
  return (
    <>
      <div className="chart-head">
        <strong>{a.title || '查询图表'}</strong>
        <select
          aria-label="展示指标"
          value={chosen || (compatible && kind !== 'pie' ? '' : metric)}
          onChange={(e) => choose(e.target.value)}
        >
          {compatible && kind !== 'pie' && <option value="">组合指标</option>}
          {numeric.map((c) => (
            <option value={c} key={c}>
              {label(c)}
            </option>
          ))}
        </select>
        <select
          aria-label="图表类型"
          value={kind}
          onChange={(e) => setKind(e.target.value as ChartKind)}
        >
          <option value="bar">柱状图</option>
          <option value="line">折线图</option>
          <option value="horizontal">条形图</option>
          <option value="pie" disabled={!pieAllowed}>
            饼图{pieAllowed ? '' : '（指标不适用）'}
          </option>
        </select>
        <button onClick={download}>下载 PNG</button>
      </div>
      <div className="chart" ref={ref} role="img" aria-label="查询结果图表" />
    </>
  )
}
