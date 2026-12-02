import { useEffect, useState } from 'react'
import { ArrowLeft, RefreshCw } from 'lucide-react'
import {
  EarlierTurns,
  SessionPages,
  api,
  CopyButton,
  Modal,
  stamp,
  useDebounce,
  useApp,
  useRun,
} from './shared'
import { Metadata, Result } from './Answer'
import type { Detail, Session, SessionPage } from './types'
export default function Logs({
  back,
  resume,
}: {
  back: () => void
  resume: (id: string) => void
}) {
  const { identity } = useApp()
  const [days, setDays] = useState('30'),
    [q, setQ] = useState(''),
    [user, setUser] = useState(''),
    [ver, setVer] = useState(0),
    [rows, setRows] = useState<Session[]>([]),
    [detail, setDetail] = useState<Detail | null>(null),
    run = useRun()
  const [page, setPage] = useState(1)
  const [total, setTotal] = useState(0)
  const query = useDebounce(q)
  useEffect(() => {
    let alive = true
    run(async () => {
      const r = await api<SessionPage>(
        '/sessions?' +
          new URLSearchParams({ days, q: query, user, page: String(page) }),
      )
      if (alive) {
        setRows(r.items)
        setTotal(r.total)
        if (!r.items.length && page > 1)
          setPage(Math.max(1, Math.ceil(r.total / 100)))
      }
    })
    return () => {
      alive = false
    }
  }, [days, query, user, ver, page])
  return (
    <section className="admin">
      <button onClick={back}>
        <ArrowLeft />
        返回对话
      </button>
      <h1>对话日志</h1>
      <article className="box">
        <div className="filters">
          <select
            aria-label="时间范围"
            value={days}
            onChange={(e) => {
              setDays(e.target.value)
              setPage(1)
            }}
          >
            {['7', '30', '90', 'all'].map((v) => (
              <option key={v} value={v}>
                {v === 'all' ? '全部时间' : '过去 ' + v + ' 天'}
              </option>
            ))}
          </select>
          <select
            aria-label="用户筛选"
            value={user}
            onChange={(e) => {
              setUser(e.target.value)
              setPage(1)
            }}
          >
            <option value="">全部用户</option>
            <option>{identity.name}</option>
          </select>
          <input
            placeholder="搜索会话标题"
            value={q}
            onChange={(e) => {
              setQ(e.target.value)
              setPage(1)
            }}
          />
          <button onClick={() => setVer(ver + 1)}>
            <RefreshCw />
            刷新
          </button>
          <small>共 {total} 条</small>
          <SessionPages page={page} total={total} select={setPage} />
        </div>
        <div className="table-wrap">
          <table>
            <thead>
              <tr>
                {[
                  '标题',
                  '用户',
                  '消息数',
                  '反馈状态',
                  '更新时间',
                  '创建时间',
                ].map((s) => (
                  <th key={s}>{s}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.map((r) => (
                <tr
                  className="clickable"
                  key={r.id}
                  onClick={() =>
                    run(async () => setDetail(await api('/sessions/' + r.id)))
                  }
                >
                  <td>
                    <button className="text-btn">{r.title}</button>
                  </td>
                  <td>{r.user_name}</td>
                  <td>{r.message_count}</td>
                  <td>{r.feedback_count ? '已反馈' : '无反馈'}</td>
                  <td>{stamp(r.updated_at)}</td>
                  <td>{stamp(r.created_at)}</td>
                </tr>
              ))}
            </tbody>
          </table>
          {!rows.length && <p className="empty">暂无对话记录</p>}
        </div>
      </article>
      {detail && (
        <Modal drawer title={detail.title} close={() => setDetail(null)}>
          <button onClick={() => resume(detail.id)}>在对话中继续追问</button>
          <small>会话 ID {detail.id}</small>
          <CopyButton value={detail.id} title="复制会话 ID" />
          <EarlierTurns session={detail} update={setDetail} />
          {detail.turns.map((t) => (
            <section key={t.id}>
              <h3 className="user-bubble">{t.question}</h3>
              <Result a={t.answer} />
              <Metadata a={t.answer} />
            </section>
          ))}
        </Modal>
      )}
    </section>
  )
}
