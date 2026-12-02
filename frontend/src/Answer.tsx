import { lazy, Suspense, useState } from 'react'
import {
  Bot,
  ChevronRight,
  Download,
  CheckCircle2,
  LoaderCircle,
  AlertCircle,
} from 'lucide-react'
import {
  CopyButton,
  fmt,
  isAttainment,
  isRate,
  isYear,
  label,
  stamp,
} from './shared'
import type { Answer, Step } from './types'

const Chart = lazy(() => import('./Chart'))
export function statLines(a: Answer) {
  if (a.kind === 'text') return []
  return [
    `共 ${a.rows.length} 条记录`,
    ...a.stats
      .filter((s) => !isYear(s.column))
      .map((s) => {
        const number = (v: number) => fmt(v, s.column, true)
        const aggregates =
          !isRate(s.column) && s.additive !== false
            ? `合计 ${number(s.total)}，平均 ${number(s.mean)}，`
            : ''
        return `${label(s.column)}：${aggregates}最高 ${number(s.max)} ${s.max_label}，最低 ${number(s.min)} ${s.min_label}`
      }),
  ]
}
export function answerText(a: Answer) {
  if (a.kind === 'text') return a.findings.join('\n')
  return [
    ...(a.criteria || []),
    '数据发现',
    ...(a.cards ?? []).map((card) =>
      [card.label, card.value, card.detail].filter(Boolean).join(' '),
    ),
    ...a.findings,
    '数据表格',
    a.columns.map(label).join('\t'),
    ...a.rows.map((r) => r.map((v, i) => fmt(v, a.columns[i])).join('\t')),
    '数据统计',
    ...statLines(a),
    '数据可视化',
    a.chart_reason,
    '分析过程',
    ...a.steps.filter((_, i) => i !== 2).map((s) => s.title + ' · ' + s.detail),
    '取数 SQL',
    a.sql,
    ...a.followups,
    a.model + ' · ' + stamp(a.created_at),
  ].join('\n')
}
function download(a: Answer) {
  const cell = (v: string | number | null) => {
    let s = String(v ?? '')
    if (typeof v === 'string' && /^[\s]*[=+@-]/.test(s)) s = "'" + s
    return '"' + s.replaceAll('"', '""') + '"'
  }
  const blob = new Blob(
    [
      '\ufeff',
      [
        a.columns.map(label),
        ...a.rows,
        [],
        [a.effective_question || a.title || '问数结果'],
        [a.created_at],
        ...(
          a.criteria || a.steps.filter((_, i) => i < 2).map((s) => s.detail)
        ).map((s) => [s]),
      ]
        .map((r) => r.map(cell).join(','))
        .join('\r\n'),
    ],
    { type: 'text/csv;charset=utf-8' },
  )
  const url = URL.createObjectURL(blob),
    el = document.createElement('a')
  el.href = url
  el.download =
    (a.title || '问数结果').slice(0, 48).replace(/[\\/:*?\x22<>|]/g, '_') +
    '-' +
    a.created_at.slice(0, 10) +
    '.csv'
  el.click()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}
export function Analysis({
  steps,
  live = false,
  execution,
}: {
  steps: Step[]
  live?: boolean
  execution?: Answer['execution']
}) {
  return (
    <details className="analysis" open={live || undefined}>
      <summary>
        <ChevronRight />
        分析过程 <small>{live ? '执行进度' : '点击展开'}</small>
      </summary>
      <ol>
        {steps.map((s, i) => (
          <li key={i} className={s.state}>
            {s.state === 'running' ? (
              <LoaderCircle className="spin" />
            ) : s.state === 'error' ? (
              <AlertCircle />
            ) : (
              <CheckCircle2 />
            )}
            <div>
              <strong>{s.title}</strong>
              {i === 2 && s.detail ? (
                <div className="code">
                  <CopyButton value={s.detail} title="复制 SQL" />
                  <pre>{s.detail}</pre>
                </div>
              ) : (
                <p>{s.detail}</p>
              )}
            </div>
          </li>
        ))}
      </ol>
      {execution && (
        <div>
          <p>
            引擎配置 {execution.configured_model} · SQL 来源{' '}
            {execution.plan_source}
            {' · '}结论来源 {execution.summary_source}
          </p>
          <p>
            取数 {execution.query_ms} ms · SQL 修正 {execution.repairs} 次
            {' · '}在线调用 {execution.calls.length} 次
          </p>
          {execution.calls.map((c, i) => (
            <p key={i}>
              {c.stage === 'sql' ? 'SQL 规划' : '结果摘要'} · 请求{' '}
              {c.requested_model}
              {' · '}服务端返回 {c.response_model ?? '未提供'}
              {' · '}
              {c.effort === 'high' ? '请求高思考强度' : '服务默认强度'}
              {' · '}
              {c.elapsed_ms} ms · Token {c.tokens ?? '未返回'}
              {' · '}
              {c.status === 'ok' ? '成功' : '未采用'}
            </p>
          ))}
        </div>
      )}
    </details>
  )
}
export function Result({
  a,
  drill,
  exportId,
  version,
}: {
  a: Answer
  drill?: (q: string) => void
  exportId?: string
  version?: number
}) {
  const legacyLimit = a.total_rows === undefined && a.rows.length >= 500
  const [filter, setFilter] = useState('')
  const [page, setPage] = useState(0)
  const [sort, setSort] = useState({ index: -1, direction: 1 })
  const [focus, setFocus] = useState('')
  const filtered = a.rows.filter(
    (row) =>
      !filter ||
      row.some((v) =>
        String(v ?? '')
          .toLowerCase()
          .includes(filter.toLowerCase()),
      ),
  )
  if (sort.index >= 0)
    filtered.sort((l, r) => {
      const x = l[sort.index],
        y = r[sort.index]
      return (
        sort.direction *
        (typeof x === 'number' && typeof y === 'number'
          ? x - y
          : String(x ?? '').localeCompare(String(y ?? ''), 'zh-CN', {
              numeric: true,
            }))
      )
    })
  const start =
    Math.min(page, Math.max(0, Math.ceil(filtered.length / 50) - 1)) * 50
  const period =
    a.period_label === '全部预计落地年度'
      ? ''
      : a.period_label || a.effective_question?.match(/20\d{2}年/)?.[0] || ''
  const askDrill = (action: string) => {
    drill?.(
      [period, ...new Set([...(a.filter_labels || []), focus]), action].join(
        ' ',
      ),
    )
    setFocus('')
  }

  const head = (
    <div className="ai-head">
      <i>
        <Bot />
      </i>
      <strong>AI 问数助手</strong>
      <small>{a.model}</small>
    </div>
  )
  if (a.kind === 'text')
    return (
      <>
        {head}
        {a.findings.map((line, i) => (
          <p key={i}>{line}</p>
        ))}
      </>
    )
  const constantYears = a.columns.map(
    (c, i) =>
      isYear(c) &&
      a.rows.length > 0 &&
      a.rows[0][i] != null &&
      a.rows.every((row) => row[i] === a.rows[0][i]),
  )
  const visible = a.columns.map((_, i) => i).filter((i) => !constantYears[i])
  if (!visible.length) visible.push(...a.columns.map((_, i) => i))
  return (
    <>
      {head}
      <div className="query-criteria" aria-label="本次查询口径">
        {(a.criteria || a.steps.slice(0, 2).map((s) => s.detail)).map(
          (s, i) => (
            <div key={i}>{s}</div>
          ),
        )}
      </div>
      <Analysis steps={a.steps} execution={a.execution} />
      <h4>
        <em>1</em>数据发现
      </h4>
      {!!a.cards?.length && (
        <div className="report-kpis">
          {a.cards.map((card) => (
            <div key={card.label}>
              <small>{card.label}</small>
              <strong>{card.value}</strong>
              {card.detail && <span>{card.detail}</span>}
            </div>
          ))}
        </div>
      )}
      <ul className="business-findings">
        {a.findings.map((s, i) => {
          const split = s.indexOf('｜')
          return (
            <li key={i}>
              {split < 0 ? (
                s
              ) : (
                <>
                  <strong>{s.slice(0, split)}</strong> {s.slice(split + 1)}
                </>
              )}
            </li>
          )
        })}
      </ul>
      <div className="row between">
        <h4>
          <em>2</em>数据表格
        </h4>
        {exportId && (
          <a
            href={'/api/answers/' + exportId + '/workbook?version=' + version}
            download
          >
            {legacyLimit ? 'Excel 历史快照' : 'Excel 完整报告'}
          </a>
        )}
        <button title="导出 CSV" onClick={() => download(a)}>
          <Download /> CSV
        </button>
      </div>
      {constantYears.some(Boolean) && (
        <p className="table-period">
          {a.columns
            .flatMap((c, i) =>
              constantYears[i] ? [label(c) + ' ' + a.rows[0][i]] : [],
            )
            .join(' · ')}
        </p>
      )}
      {legacyLimit && (
        <p role="note">
          历史快照最多保留 500 条，实际总数未知。可重新查询完整结果。
        </p>
      )}
      <div className="result-tools">
        <input
          aria-label="搜索结果"
          placeholder="搜索结果"
          value={filter}
          onChange={(e) => {
            setFilter(e.target.value)
            setPage(0)
          }}
        />
        <small>
          共 {a.rows.length} 条 · 当前 {filtered.length ? start + 1 : 0}–
          {Math.min(start + 50, filtered.length)} 条
          {filter && '（筛选后 ' + filtered.length + ' 条）'}
        </small>
        {filtered.length > 50 && (
          <>
            <button disabled={!start} onClick={() => setPage(start / 50 - 1)}>
              上一页
            </button>
            <button
              disabled={start + 50 >= filtered.length}
              onClick={() => setPage(start / 50 + 1)}
            >
              下一页
            </button>
          </>
        )}
      </div>
      {focus && drill && (
        <div className="result-tools">
          <strong>{focus}</strong>
          <button onClick={() => askDrill('每月收入趋势')}>查看月度收入</button>
          <button onClick={() => askDrill('各产品线收入分布')}>
            按产品线查看
          </button>
          <button onClick={() => askDrill('高风险项目名称和金额')}>
            查看高风险项目
          </button>
          <button onClick={() => setFocus('')}>关闭</button>
        </div>
      )}
      <div className="table-wrap">
        <table>
          <thead>
            <tr>
              {visible.map((i) => (
                <th
                  key={i}
                  aria-sort={
                    sort.index !== i
                      ? 'none'
                      : sort.direction === 1
                        ? 'ascending'
                        : 'descending'
                  }
                >
                  <button
                    title="点击排序"
                    onClick={() => {
                      setSort({
                        index: i,
                        direction: sort.index === i ? -sort.direction : 1,
                      })
                      setPage(0)
                    }}
                  >
                    {label(a.columns[i])}
                  </button>
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {filtered.slice(start, start + 50).map((r, i) => (
              <tr key={i}>
                {visible.map((j) => {
                  const value = r[j],
                    col = a.columns[j]
                  const status =
                    isAttainment(col) && typeof value === 'number'
                      ? value >= 100
                        ? 'met'
                        : value >= 80
                          ? 'near'
                          : 'low'
                      : ''
                  return (
                    <td key={j}>
                      {status ? (
                        <span className={'rate ' + status}>
                          {fmt(value, col)}
                        </span>
                      ) : drill &&
                        typeof value === 'string' &&
                        /经营单元|行业|产品线/.test(col) ? (
                        <button
                          className="text-btn"
                          onClick={() => setFocus(value)}
                        >
                          {value}
                        </button>
                      ) : typeof value === 'number' &&
                        /同比|缺口|差距/.test(col) ? (
                        <span
                          className={
                            (/缺口|差距/.test(col) ? value < 0 : value > 0)
                              ? 'favorable'
                              : value === 0
                                ? ''
                                : 'unfavorable'
                          }
                        >
                          {fmt(value, col)}
                        </span>
                      ) : (
                        fmt(value, col)
                      )}
                    </td>
                  )
                })}
              </tr>
            ))}
          </tbody>
        </table>
        {!filtered.length && <p className="empty">暂无匹配记录</p>}
      </div>
      <details className="detail-stats">
        <summary>3 数据统计 · {a.rows.length} 条记录</summary>
        <ul>
          {statLines(a).map((s) => (
            <li key={s}>{s}</li>
          ))}
        </ul>
      </details>
      <h4>
        <em>4</em>数据可视化
      </h4>
      <p>{a.chart_reason}</p>
      <Suspense fallback={<p>正在载入图表…</p>}>
        <Chart a={a} onFocus={drill ? setFocus : undefined} />
      </Suspense>
    </>
  )
}
export function Metadata({ a }: { a: Answer }) {
  return (
    <small className="meta">
      {(a.elapsed_ms / 1000).toFixed(2)}s · Token {a.tokens ?? '未返回'} ·{' '}
      {stamp(a.created_at)}
    </small>
  )
}
