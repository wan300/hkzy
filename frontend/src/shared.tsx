import {
  createContext,
  useContext,
  useEffect,
  useRef,
  useState,
  type ReactNode,
  type Dispatch,
  type SetStateAction,
} from 'react'
import { Check, Copy, X } from 'lucide-react'
import type { Config, Detail } from './types'

export async function api<T>(
  path: string,
  method = 'GET',
  body?: unknown,
): Promise<T> {
  const r = await fetch('/api' + path, {
    method,
    headers: {
      'X-QA-Request': '1',
      ...(body ? { 'Content-Type': 'application/json' } : {}),
    },
    body: body ? JSON.stringify(body) : undefined,
  })
  if (!r.ok) {
    const data = await r.json().catch(() => ({}))
    throw Error(
      typeof data.detail === 'string'
        ? data.detail
        : '请求失败（' + r.status + '）',
    )
  }
  return r.json()
}
export const isYear = (col: string) =>
  /(?:年度|年份)$|^(fiscal_year|year)$/i.test(col)
export const isRate = (col: string) =>
  /pct|percent|_rate|百分比|百分数|[%％]|占比|率|同比增幅|环比增幅/i.test(col)
export const isAttainment = (col: string) =>
  /完成率|达成率|attainment|completion_rate/i.test(col)
export const isAmount = (col: string) =>
  /万元|金额|收入|目标|缺口|差距|回款|revenue|amount|target/i.test(col) &&
  !isRate(col)
const decimals = new Intl.NumberFormat('zh-CN', {
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
})
export function fmt(v: unknown, col = '', statistic = false) {
  if (typeof v !== 'number') return String(v ?? '—')
  if (isYear(col) || /^(月份|季度|month|quarter)$/i.test(col)) return String(v)
  if (isRate(col)) return decimals.format(v) + '%'
  if (statistic || isAmount(col)) return decimals.format(v)
  return v.toLocaleString('zh-CN', { maximumFractionDigits: 2 })
}
export const stamp = (v: string) =>
  new Date(v).toLocaleString('zh-CN', { hour12: false })
export function label(col: string) {
  if (/^(fiscal_year|year)$/i.test(col)) return '年度'
  if (isRate(col)) {
    const name = col.replace(/[_\s（(]*(?:百分比|百分数|pct|[%％])[)）]?$/i, '')
    return (name || col) + '（%）'
  }
  if (isAmount(col)) return col.replace(/[_\s（(]*万元[)）]?$/, '') + '（万元）'
  return col
}
export type Tone = 'success' | 'warning' | 'error' | 'info'
export type Identity = { name: string; role: 'admin' | 'reviewer' | 'user' }
export const AppContext = createContext<{
  identity: Identity
  cfg: Config
  save: (x: Partial<Config>) => Promise<void>
  notify: (s: string, t?: Tone) => void
  refreshBell: () => Promise<void>
  collapse: () => void
}>(null!)
export const useApp = () => useContext(AppContext)
export function useRun() {
  const { notify } = useApp()
  return (fn: () => Promise<unknown>) => {
    void fn().catch((e) => notify(e.message || '操作失败', 'error'))
  }
}
export function useDebounce<T>(v: T, ms = 250) {
  const [value, set] = useState(v)
  useEffect(() => {
    const t = setTimeout(() => set(v), ms)
    return () => clearTimeout(t)
  }, [v, ms])
  return value
}
export function Modal({
  title,
  close,
  children,
  wide = false,
  drawer = false,
}: {
  title: string
  close: () => void
  children: ReactNode
  wide?: boolean
  drawer?: boolean
}) {
  const ref = useRef<HTMLDialogElement>(null)
  useEffect(() => {
    const d = ref.current!
    d.showModal()
    return () => d.close()
  }, [])
  return (
    <dialog
      ref={ref}
      className={drawer ? 'drawer' : wide ? 'modal wide' : 'modal'}
      aria-label={title}
      onCancel={(e) => {
        e.preventDefault()
        close()
      }}
      onClick={(e) => {
        if (e.target === ref.current) {
          const r = ref.current!.getBoundingClientRect()
          if (
            e.clientX < r.left ||
            e.clientX > r.right ||
            e.clientY < r.top ||
            e.clientY > r.bottom
          )
            close()
        }
      }}
    >
      <header>
        <h2>{title}</h2>
        <button className="icon" title="关闭" onClick={close}>
          <X />
        </button>
      </header>
      {children}
    </dialog>
  )
}
export function Actions({
  close,
  confirm,
  text = '保存',
  disabled = false,
}: {
  close: () => void
  confirm: () => unknown
  text?: string
  disabled?: boolean
}) {
  return (
    <footer className="actions">
      <button onClick={close}>取消</button>
      <button className="primary" disabled={disabled} onClick={confirm}>
        {text}
      </button>
    </footer>
  )
}
export function CopyButton({
  value,
  title = '复制',
}: {
  value: string
  title?: string
}) {
  const [done, set] = useState(false),
    { notify } = useApp()
  const timer = useRef<ReturnType<typeof setTimeout>>()
  useEffect(() => () => clearTimeout(timer.current), [])
  async function copy() {
    try {
      try {
        await navigator.clipboard.writeText(value)
      } catch {
        const el = document.createElement('textarea')
        el.value = value
        ;(document.querySelector('dialog[open]') || document.body).append(el)
        el.select()
        try {
          if (!document.execCommand('copy')) throw Error()
        } finally {
          el.remove()
        }
      }
      set(true)
      clearTimeout(timer.current)
      timer.current = setTimeout(() => set(false), 1500)
    } catch {
      notify('复制失败，请手动选择文本。', 'error')
    }
  }
  return (
    <button className="icon" title={done ? '已复制' : title} onClick={copy}>
      {done ? <Check /> : <Copy />}
    </button>
  )
}

export function EarlierTurns({
  session,
  update,
}: {
  session: Detail | null
  update: Dispatch<SetStateAction<Detail | null>>
}) {
  const run = useRun()
  const [busy, setBusy] = useState(false)
  if (!session?.next_before) return null
  const cursor = session.next_before
  return (
    <button
      disabled={busy}
      onClick={() =>
        run(async () => {
          setBusy(true)
          try {
            const older = await api<Detail>(
              '/sessions/' +
                session.id +
                '?before=' +
                encodeURIComponent(cursor),
            )
            update((current) =>
              current?.id === session.id && current.next_before === cursor
                ? {
                    ...current,
                    turns: [...older.turns, ...current.turns],
                    next_before: older.next_before,
                  }
                : current,
            )
          } finally {
            setBusy(false)
          }
        })
      }
    >
      加载更早对话
    </button>
  )
}

export function SessionPages({
  page,
  total,
  select,
}: {
  page: number
  total: number
  select: (page: number) => void
}) {
  if (total <= 100 && page === 1) return null
  return (
    <div className="row">
      <button disabled={page <= 1} onClick={() => select(page - 1)}>
        上一页
      </button>
      <span>
        {page} / {Math.max(1, Math.ceil(total / 100))}
      </span>
      <button disabled={page * 100 >= total} onClick={() => select(page + 1)}>
        下一页
      </button>
    </div>
  )
}
