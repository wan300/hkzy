import { useEffect, useRef, useState } from 'react'
import {
  ArrowRight,
  Bot,
  ChevronLeft,
  Database,
  History,
  PanelLeft,
  Plus,
  Trash2,
  Star,
  Pencil,
  RotateCw,
  MessageSquareWarning,
  Volume2,
  Mic,
  Square,
  Zap,
  X,
  Ellipsis,
  Pin,
  CornerDownLeft,
  FileBarChart,
  ChartNoAxesCombined,
  Layers3,
  LoaderCircle,
} from 'lucide-react'
import {
  EarlierTurns,
  SessionPages,
  useDebounce,
  Actions,
  Modal,
  CopyButton,
  api,
  useApp,
  useRun,
} from './shared'
import { Analysis, Metadata, Result, answerText } from './Answer'
import { useSpeech } from './speech'
import { useQuestionSend } from './useQuestionSend'
import Logs from './Logs'
import type { Detail, Session, SessionPage, Source, Turn, Quick } from './types'

type SessionAction = {
  type: 'rename' | 'delete'
  title: string
  id: string
  name: string
}

function Picker({
  sources,
  selected,
  done,
  close,
}: {
  sources: Source[]
  selected: string[]
  done: (s: string[]) => Promise<void>
  close: () => void
}) {
  const [sel, set] = useState(selected)
  const [saving, setSaving] = useState(false)
  const run = useRun()
  const dismiss = () => {
    if (!saving) close()
  }
  const [catalog, showCatalog] = useState(false)
  const [advanced, setAdvanced] = useState(false)
  function toggleGroup(group: string) {
    const ids = sources.filter((s) => s.group === group).map((s) => s.id)
    set(
      ids.every((id) => sel.includes(id))
        ? sel.filter((id) => !ids.includes(id))
        : [...new Set([...sel, ...ids])],
    )
  }
  return (
    <Modal title="选择数据源" close={dismiss}>
      <fieldset className="picker-inputs" disabled={saving}>
        <div className="row">
          <button onClick={() => set(sources.map((s) => s.id))}>全选</button>
          <button
            onClick={() => {
              set([])
              setAdvanced(true)
            }}
          >
            取消全选
          </button>
          <small>已选 {sel.length} 项</small>
        </div>
        <fieldset className="sources">
          <legend>业务主题</legend>
          {['销售实绩', '年度目标', '商机管道'].map((topic) => (
            <button
              key={topic}
              type="button"
              onClick={() =>
                set(
                  sources
                    .filter(
                      (s) =>
                        s.topic === topic ||
                        (topic === '年度目标' && s.id === 'sales_ledger'),
                    )
                    .map((s) => s.id),
                )
              }
            >
              {topic}
            </button>
          ))}
        </fieldset>
        <div className="row">
          <button onClick={() => setAdvanced(!advanced)}>
            高级限定 · {sel.length} 项
          </button>
          <button onClick={() => showCatalog(!catalog)}>数据目录与口径</button>
        </div>
        {catalog &&
          sources.map((s) => (
            <details key={s.id}>
              <summary>
                {s.name} · {s.topic}
              </summary>
              <p>
                {s.description}。业务记录覆盖至 {s.coverage}。
              </p>
              <small>字段：{s.fields.join('、')}</small>
            </details>
          ))}
        {advanced &&
          ['台账数据', '统计报表'].map((g) => (
            <fieldset key={g} className="sources">
              <legend>
                <button
                  type="button"
                  className="text-btn"
                  onClick={() => toggleGroup(g)}
                  title={'切换' + g}
                >
                  {g}
                </button>
              </legend>
              {sources
                .filter((s) => s.group === g)
                .map((s) => (
                  <label key={s.id}>
                    <input
                      type="checkbox"
                      checked={sel.includes(s.id)}
                      onChange={(e) =>
                        set(
                          e.target.checked
                            ? [...sel, s.id]
                            : sel.filter((k) => k !== s.id),
                        )
                      }
                    />
                    {s.name}
                  </label>
                ))}
            </fieldset>
          ))}
      </fieldset>
      <Actions
        close={dismiss}
        disabled={saving}
        text={saving ? '保存中…' : '确定'}
        confirm={() => {
          setSaving(true)
          run(async () => {
            try {
              await done(sel)
            } finally {
              setSaving(false)
            }
          })
        }}
      />
    </Modal>
  )
}
export default function Chat() {
  const { cfg, notify, refreshBell, collapse } = useApp(),
    run = useRun()
  const [ready, setReady] = useState(false)
  const [initFailure, setInitFailure] = useState(false)
  const [sources, setSources] = useState<Source[]>([]),
    [scope, setScope] = useState<string[]>([]),
    [picker, setPicker] = useState(false)
  const [history, setHistory] = useState(
      localStorage.getItem('qa.history') === '1',
    ),
    [sessions, setSessions] = useState<Session[]>([]),
    [session, setSession] = useState<Detail | null>(null),
    [logs, setLogs] = useState(false)
  const [text, setText] = useState(''),
    [quick, setQuick] = useState<Quick>({ hot: [], favorites: [] }),
    [panel, setPanel] = useState(false),
    [tab, setTab] = useState<'hot' | 'favorites'>('hot')
  const [menu, setMenu] = useState(''),
    [action, setAction] = useState<SessionAction | null>(null),
    [name, setName] = useState('')
  const [editing, setEditing] = useState(''),
    [draft, setDraft] = useState(''),
    [feedback, setFeedback] = useState<Turn | null>(null),
    [reason, setReason] = useState(''),
    [submitting, setSubmitting] = useState(false)
  const revision = useRef(0),
    alive = useRef(true),
    end = useRef<HTMLDivElement>(null),
    input = useRef<HTMLTextAreaElement>(null)
  const [pins, setPins] = useState<
    { question: string; scope: string[]; headline: string; saved_at: string }[]
  >([])
  async function loadPins() {
    setPins(await api('/pins'))
  }
  const [quickSearch, setQuickSearch] = useState('')
  const [historySearch, setHistorySearch] = useState('')
  const [historyDays, setHistoryDays] = useState('30')
  const [historyPage, setHistoryPage] = useState(1)
  const [historyTotal, setHistoryTotal] = useState(0)
  const search = useDebounce(historySearch)
  const historyQuery = useRef({
    days: historyDays,
    page: historyPage,
    q: search,
    revision: 0,
  })
  const quickRevision = useRef(0)
  const [category, setCategory] = useState('数据异常')
  const voice = useSpeech(setText)
  const { pending, steps, failure, clearFailure, send, stop } = useQuestionSend(
    {
      session,
      scope,
      restoreDraft: setText,
      onSaved: showSavedAnswer,
      onStart() {
        revision.current++
        clean()
        collapse()
      },
    },
  )
  function storeScope(next: string[], sid = session?.id || 'new') {
    setScope(next)
    sessionStorage.setItem('qa.scope.' + sid, JSON.stringify(next))
  }
  function restoreScope(id: string, fallback: string[]) {
    const raw = sessionStorage.getItem('qa.scope.' + id)
    try {
      return raw ? (JSON.parse(raw) as string[]) : fallback
    } catch {
      return fallback
    }
  }
  function clean() {
    voice.stopMic()
    voice.stopVoice()
    setMenu('')
    setEditing('')
    setPanel(false)
    clearFailure()
    setText('')
  }
  function remember(s: Detail | null) {
    setSession(s)
    if (s) sessionStorage.setItem('qa.session', s.id)
    else sessionStorage.removeItem('qa.session')
  }
  async function loadList() {
    const request = ++historyQuery.current.revision
    const { days, page, q } = historyQuery.current
    const result = await api<SessionPage>(
      '/sessions?' + new URLSearchParams({ days, q, page: String(page) }),
    )
    if (alive.current && request === historyQuery.current.revision) {
      setSessions(result.items)
      setHistoryTotal(result.total)
      if (!result.items.length && page > 1)
        setHistoryPage(Math.max(1, Math.ceil(result.total / 100)))
    }
  }
  async function loadQuick() {
    const request = ++quickRevision.current
    const q = await api<Quick>('/quick')
    if (alive.current && request === quickRevision.current) setQuick(q)
  }
  async function select(id: string, available = sources.map((s) => s.id)) {
    const token = ++revision.current
    clean()
    const s = await api<Detail>('/sessions/' + id)
    if (token !== revision.current || !alive.current) return
    remember(s)
    const last = [...s.turns].reverse().find((t) => t.answer.scope)
      ?.answer.scope
    setScope(s.scope ?? restoreScope(id, last ?? available))
    collapse()
    setLogs(false)
  }
  function fresh() {
    revision.current++
    clean()
    remember(null)
    setScope(
      restoreScope(
        'new',
        sources.map((s) => s.id),
      ),
    )
    setLogs(false)
    input.current?.focus()
  }
  useEffect(() => {
    alive.current = true
    run(async () => {
      try {
        const list = await api<Source[]>('/sources')
        if (alive.current) {
          setSources(list)
          const last = sessionStorage.getItem('qa.session')
          const ids = list.map((s) => s.id)
          if (last) {
            try {
              await select(last, ids)
            } catch (e) {
              sessionStorage.removeItem('qa.session')
              setScope(restoreScope('new', ids))
              throw e
            }
          } else setScope(restoreScope('new', ids))
          setReady(true)
        }
      } catch (error) {
        if (alive.current) setInitFailure(true)
        throw error
      }
    })
    run(loadQuick)
    run(loadPins)
    return () => {
      alive.current = false
      revision.current++
    }
  }, [])
  useEffect(() => {
    if (!cfg.hot) setTab('favorites')
  }, [cfg.hot])
  useEffect(() => {
    if (!panel && !menu) return
    const close = (e: MouseEvent) => {
      const el = e.target as HTMLElement
      if (!el.closest('.composer')) setPanel(false)
      if (!el.closest('.session-line')) setMenu('')
    }
    document.addEventListener('click', close)
    return () => document.removeEventListener('click', close)
  }, [panel, menu])
  useEffect(() => {
    end.current?.scrollIntoView({ block: 'end' })
  }, [pending, session?.id, session?.turns.at(-1)?.id])
  useEffect(() => {
    if (input.current) {
      input.current.style.height = 'auto'
      input.current.style.height =
        Math.min(120, input.current.scrollHeight) + 'px'
    }
  }, [text, logs])
  useEffect(() => {
    Object.assign(historyQuery.current, {
      days: historyDays,
      q: search,
      page: historyPage,
    })
    run(loadList)
  }, [historyDays, search, historyPage])
  function toggleHistory() {
    setHistory(!history)
    localStorage.setItem('qa.history', history ? '0' : '1')
  }
  async function showSavedAnswer(id: string, sources: string[]) {
    try {
      sessionStorage.setItem('qa.session', id)
      const latest = await api<Detail>('/sessions/' + id)
      if (!alive.current) return
      remember(latest)
      storeScope(sources, id)
    } catch {
      if (alive.current) {
        setInitFailure(true)
        setReady(false)
        notify('答案已保存，请重新加载会话查看结果', 'warning')
      }
      return
    }
    void Promise.all([loadList(), loadQuick()]).catch(() => {
      if (alive.current)
        notify('答案已保存，历史或快捷提问列表刷新失败', 'warning')
    })
  }
  function star(q: string) {
    run(async () => {
      await api('/favorites', 'PUT', {
        question: q,
        selected: !quick.favorites.includes(q),
      })
      await loadQuick()
      notify(quick.favorites.includes(q) ? '已取消收藏' : '已收藏', 'success')
    })
  }
  function openAction(
    type: SessionAction['type'],
    title: string,
    s: Pick<Session, 'id' | 'title'>,
  ) {
    setAction({ type, title, id: s.id, name: s.title })
    setName(s.title)
    setMenu('')
  }
  async function sessionAction() {
    if (!action) return
    if (action.type === 'rename') {
      await api('/sessions/' + action.id, 'PATCH', { title: name })
      if (session?.id === action.id)
        setSession({ ...session, title: name.trim() })
    } else if (action.type === 'delete') {
      await api('/sessions/' + action.id, 'DELETE')
      if (session?.id === action.id) fresh()
    }
    setAction(null)
    await loadList()
  }
  function live() {
    return (
      <article className="reply live">
        <div className="ai-head">
          <i>
            <LoaderCircle className="spin" />
          </i>
          <strong>正在分析</strong>
        </div>
        {!!steps.length && <Analysis steps={steps} live />}
      </article>
    )
  }
  function ageGroup(s: Session) {
    if (s.is_pinned) return '已置顶'
    const day = new Date(s.updated_at),
      now = new Date()
    if (day.toDateString() === now.toDateString()) return '今天'
    return now.getTime() - day.getTime() < 7 * 86400000 ? '近 7 天' : '更早'
  }
  const matches = sessions.filter((s) => s.title.includes(historySearch))
  const icons = [ChartNoAxesCombined, Layers3, FileBarChart]
  if (!ready)
    return (
      <section className="admin" role="status">
        {initFailure ? (
          <button onClick={() => location.reload()}>
            重新加载会话和数据源
          </button>
        ) : (
          '正在读取会话和数据源…'
        )}
      </section>
    )
  if (logs)
    return (
      <Logs
        back={() => setLogs(false)}
        resume={(id) => run(() => select(id))}
      />
    )
  return (
    <div className="workspace">
      <aside
        className={'history ' + (history ? 'shown' : '')}
        aria-hidden={!history}
      >
        <div className="history-inner">
          <div className="row">
            <button className="icon" title="收起历史" onClick={toggleHistory}>
              <ChevronLeft />
            </button>
            <strong>会话历史</strong>
            <select
              aria-label="历史范围"
              value={historyDays}
              onChange={(e) => {
                setHistoryDays(e.target.value)
                setHistoryPage(1)
              }}
            >
              <option value="7">近7天</option>
              <option value="30">近30天</option>
              <option value="all">全部时间</option>
            </select>
          </div>
          <button className="new-session" disabled={!!pending} onClick={fresh}>
            <Plus />
            开启新对话
          </button>
          <input
            aria-label="搜索历史"
            placeholder="搜索历史"
            value={historySearch}
            onChange={(e) => {
              setHistorySearch(e.target.value)
              setHistoryPage(1)
            }}
          />
          {['已置顶', '今天', '近 7 天', '更早'].map((group) => {
            const items = matches.filter((s) => ageGroup(s) === group)
            return (
              items.length > 0 && (
                <section key={group}>
                  <small>{group}</small>
                  {items.map((s) => (
                    <div
                      className={
                        'session-line ' + (s.id === session?.id ? 'active' : '')
                      }
                      key={s.id}
                    >
                      <button
                        disabled={!!pending}
                        className="session-name"
                        title={s.title}
                        onClick={() => run(() => select(s.id))}
                      >
                        {!!s.is_pinned && <Pin />}
                        {s.title}
                      </button>
                      <button
                        disabled={!!pending}
                        title="会话操作"
                        className="icon"
                        onClick={() => setMenu(menu === s.id ? '' : s.id)}
                      >
                        <Ellipsis />
                      </button>
                      {menu === s.id && (
                        <div className="pop session-pop">
                          <button
                            onClick={() =>
                              run(async () => {
                                setMenu('')
                                await api('/sessions/' + s.id, 'PATCH', {
                                  is_pinned: !s.is_pinned,
                                })
                                await loadList()
                              })
                            }
                          >
                            {s.is_pinned ? '取消置顶' : '置顶'}
                          </button>
                          <button
                            onClick={() => openAction('rename', '重命名', s)}
                          >
                            重命名
                          </button>
                          <button
                            onClick={() => openAction('delete', '删除会话', s)}
                          >
                            删除
                          </button>
                        </div>
                      )}
                    </div>
                  ))}
                </section>
              )
            )
          })}
          <SessionPages
            page={historyPage}
            total={historyTotal}
            select={setHistoryPage}
          />
          {!matches.length && <p className="empty">暂无历史会话</p>}
        </div>
      </aside>
      <div className="conversation">
        <header className="chat-head">
          <button className="icon" title="会话历史" onClick={toggleHistory}>
            <PanelLeft />
          </button>
          <strong>{session?.title || 'AI 智能问数对话'}</strong>
          <div className="row tools">
            <button
              title="选择数据源"
              disabled={!!pending}
              onClick={() => setPicker(true)}
            >
              <Database />
              <span>数据源</span>
              <b>{scope.length}</b>
            </button>
            <button
              title="对话日志"
              disabled={!!pending}
              onClick={() => {
                clean()
                setLogs(true)
              }}
            >
              <History />
              <span>对话日志</span>
            </button>
            <button
              className="icon"
              title="删除当前会话"
              disabled={!session || !!pending}
              onClick={() =>
                session && openAction('delete', '删除当前会话', session)
              }
            >
              <Trash2 />
            </button>
          </div>
        </header>
        {!session && !pending && !failure ? (
          <div className="welcome">
            <div className="welcome-inner">
              <div className="hero-icon">
                <Bot size={38} />
              </div>
              <h1>你好</h1>
              <h2>我是 AI 问数助手</h2>
              {!!pins.length && (
                <section className="pinned-queries">
                  <h3>固定分析</h3>
                  {pins.map((p) => (
                    <article
                      className="box"
                      key={p.question + JSON.stringify(p.scope)}
                    >
                      <strong>{p.question}</strong>
                      <p>{p.headline}</p>
                      <small>快照 {p.saved_at.slice(0, 10)}</small>
                      <div className="row">
                        <button
                          onClick={() => send(p.question, undefined, p.scope)}
                        >
                          按原范围重新查询
                        </button>
                        <button
                          onClick={() =>
                            run(async () => {
                              await api('/pins/remove', 'POST', p)
                              await loadPins()
                            })
                          }
                        >
                          取消固定
                        </button>
                      </div>
                    </article>
                  ))}
                </section>
              )}
              {cfg.greeting && (
                <>
                  <p>{cfg.intro}</p>
                  {!!cfg.starters.length && (
                    <div className="quick-section">
                      <h3>你可以这么问我</h3>
                      <div className="suggest-grid">
                        {cfg.starters.map((q, i) => {
                          const Icon = icons[i % icons.length]
                          return (
                            <button key={i} onClick={() => send(q)}>
                              <Icon />
                              <span>{q}</span>
                              <ArrowRight />
                            </button>
                          )
                        })}
                      </div>
                    </div>
                  )}
                </>
              )}
            </div>
          </div>
        ) : (
          <div className="chat-scroll">
            <div className="thread">
              <EarlierTurns session={session} update={setSession} />
              {session?.turns.map((t) => (
                <section className="turn" key={t.id}>
                  <div className="user-side">
                    {editing === t.id ? (
                      <div className="editor">
                        <textarea
                          autoFocus
                          value={draft}
                          maxLength={3000}
                          onChange={(e) => setDraft(e.target.value)}
                        />
                        <div className="row">
                          <button onClick={() => setEditing('')}>取消</button>
                          <button
                            className="primary"
                            disabled={!draft.trim()}
                            onClick={() => send(draft, t)}
                          >
                            {session?.turns[session.turns.length - 1]?.id ===
                            t.id
                              ? '重新发送'
                              : '从此轮新建分支'}
                          </button>
                        </div>
                      </div>
                    ) : (
                      <>
                        <div className="user-bubble">
                          {pending?.turn === t.id ? pending.q : t.question}
                        </div>
                        <div className="row mini">
                          <button
                            className={
                              'icon ' +
                              (quick.favorites.includes(t.question)
                                ? 'starred'
                                : '')
                            }
                            title="收藏"
                            onClick={() => star(t.question)}
                          >
                            <Star />
                          </button>
                          <button
                            className="icon"
                            disabled={!!pending}
                            title="编辑"
                            onClick={() => {
                              setEditing(t.id)
                              setDraft(t.question)
                            }}
                          >
                            <Pencil />
                          </button>
                          <button
                            className="icon"
                            title="重新发送"
                            disabled={!!pending}
                            onClick={() => send(t.question, t)}
                          >
                            <RotateCw />
                          </button>
                          <CopyButton value={t.question} />
                        </div>
                      </>
                    )}
                  </div>
                  {pending?.turn === t.id ? (
                    live()
                  ) : (
                    <article className="reply">
                      <Result
                        key={t.version}
                        a={t.answer}
                        exportId={t.answer_id}
                        version={t.version}
                        drill={(q) =>
                          send(q, undefined, t.answer.scope || scope)
                        }
                      />
                      {t.feedback && (
                        <p className="review-note">
                          {t.feedback.status} · {t.feedback.category}{' '}
                          {t.feedback.remark}
                          {t.feedback.status === '已处理' && (
                            <button
                              onClick={() =>
                                send(t.question, t, t.answer.scope || scope)
                              }
                            >
                              重新取数核对
                            </button>
                          )}
                        </p>
                      )}
                      <footer className="answer-foot">
                        <CopyButton
                          value={answerText(t.answer)}
                          title="复制回复"
                        />
                        <button
                          className="icon"
                          disabled={!!t.feedback}
                          title="反馈"
                          onClick={() => {
                            setCategory('数据异常')
                            setFeedback(t)
                            setReason('')
                          }}
                        >
                          <MessageSquareWarning />
                        </button>
                        {cfg.tts && (
                          <button
                            className={
                              'icon ' + (voice.playing === t.id ? 'pulse' : '')
                            }
                            title={
                              voice.playing === t.id ? '停止播报' : '语音播放'
                            }
                            onClick={() => voice.speak(t.id, t.answer)}
                          >
                            <Volume2 />
                          </button>
                        )}
                        {t.answer.sql && (
                          <button
                            onClick={() =>
                              run(async () => {
                                await api('/pins', 'PUT', {
                                  message_id: t.answer_id,
                                  version: t.version,
                                })
                                await loadPins()
                                notify('已固定到首页', 'success')
                              })
                            }
                          >
                            固定到首页
                          </button>
                        )}
                        <Metadata a={t.answer} />
                      </footer>
                      {cfg.suggest && !!t.answer.followups.length && (
                        <div className="follow">
                          <strong>下一步问题建议</strong>
                          {t.answer.followups.map((q, i) => (
                            <button
                              disabled={!!pending}
                              key={i}
                              onClick={() =>
                                send(q, undefined, t.answer.scope || scope)
                              }
                            >
                              {q}
                              <CornerDownLeft />
                            </button>
                          ))}
                        </div>
                      )}
                    </article>
                  )}
                </section>
              ))}
              {pending && !pending.turn && (
                <>
                  <div className="user-side">
                    <div className="user-bubble">{pending.q}</div>
                  </div>
                  {live()}
                </>
              )}
              {failure && (
                <article role="alert" className="reply">
                  <strong>查询未完成</strong>
                  <p>{failure.message}</p>
                  {!!steps.length && (
                    <Analysis steps={steps} execution={failure.execution} />
                  )}
                  {failure.interrupted && (
                    <button onClick={failure.interrupted.retry}>
                      重试原请求
                    </button>
                  )}
                  {!!failure.source?.length && (
                    <button
                      onClick={() => {
                        const next = [
                          ...new Set([...scope, ...(failure.source || [])]),
                        ]
                        storeScope(next)
                        send(text, failure.turn, next)
                      }}
                    >
                      补选
                      {sources
                        .filter((s) => failure.source?.includes(s.id))
                        .map((s) => s.name)
                        .join('、')}
                      并重试
                    </button>
                  )}
                  {failure.local && (
                    <button
                      onClick={() => send(text, failure.turn, scope, true)}
                    >
                      本轮使用本地引擎重试
                    </button>
                  )}
                  {!scope.length && (
                    <button onClick={() => setPicker(true)}>选择数据源</button>
                  )}
                </article>
              )}
              <div ref={end} />
            </div>
          </div>
        )}
        <footer className="compose-area">
          <div className="composer">
            {panel && (
              <section className="pop quick-pop">
                <header className="row between">
                  <strong>快捷提问</strong>
                  <button
                    className="icon"
                    title="关闭快捷提问"
                    onClick={() => setPanel(false)}
                  >
                    <X />
                  </button>
                </header>
                <div className="tabs">
                  {cfg.hot && (
                    <button
                      className={tab === 'hot' ? 'active' : ''}
                      onClick={() => setTab('hot')}
                    >
                      常问
                    </button>
                  )}
                  <button
                    className={tab === 'favorites' ? 'active' : ''}
                    onClick={() => setTab('favorites')}
                  >
                    收藏
                  </button>
                </div>
                <input
                  placeholder="搜索快捷问题"
                  value={quickSearch}
                  onChange={(e) => setQuickSearch(e.target.value)}
                />
                <small>按当前选择的 {scope.length} 项数据源查询</small>
                {quick[tab].filter((q) => q.includes(quickSearch)).length ? (
                  quick[tab]
                    .filter((q) => q.includes(quickSearch))
                    .map((q) => (
                      <div className="row" key={q}>
                        <button className="quick-item" onClick={() => send(q)}>
                          {q}
                        </button>
                        {tab === 'favorites' && (
                          <button
                            className="icon"
                            title="取消收藏"
                            onClick={() => star(q)}
                          >
                            <X />
                          </button>
                        )}
                      </div>
                    ))
                ) : (
                  <p className="empty">
                    {quickSearch
                      ? '没有匹配的快捷问题'
                      : tab === 'hot'
                        ? '暂无达到频次阈值的问题'
                        : '暂无收藏问题'}
                  </p>
                )}
              </section>
            )}
            <button
              className="icon lightning"
              disabled={!!pending}
              title="快捷提问"
              onClick={() => {
                setPanel(!panel)
                run(loadQuick)
              }}
            >
              <Zap />
            </button>
            <textarea
              ref={input}
              rows={1}
              maxLength={3000}
              disabled={!!pending || picker}
              placeholder={
                voice.recording ? '正在聆听，点击停止' : '请写下您的想法…'
              }
              value={text}
              onChange={(e) => setText(e.target.value)}
              onKeyDown={(e) => {
                if (
                  e.key === 'Enter' &&
                  !e.shiftKey &&
                  !e.nativeEvent.isComposing
                ) {
                  e.preventDefault()
                  send(text)
                }
              }}
            />
            {cfg.stt && (
              <button
                title={voice.recording ? '正在聆听，点击停止' : '语音输入'}
                className={'icon ' + (voice.recording ? 'mic pulse' : '')}
                disabled={!!pending}
                onClick={() => voice.mic(text)}
              >
                <Mic />
              </button>
            )}
            <button
              title={pending ? '停止生成' : '发送'}
              className="send"
              disabled={!pending && !text.trim()}
              onClick={() => (pending ? stop() : send(text))}
            >
              {pending ? <Square /> : <ArrowRight />}
            </button>
          </div>
        </footer>
      </div>
      {picker && (
        <Picker
          sources={sources}
          selected={scope}
          close={() => setPicker(false)}
          done={async (s) => {
            if (session)
              await api('/sessions/' + session.id, 'PATCH', { scope: s })
            storeScope(s)
            setPicker(false)
          }}
        />
      )}
      {action && (
        <Modal title={action.title} close={() => setAction(null)}>
          {action.type === 'rename' ? (
            <label>
              会话名称
              <input
                autoFocus
                maxLength={100}
                value={name}
                onChange={(e) => setName(e.target.value)}
              />
            </label>
          ) : (
            <p>
              确认清除「{action.name}
              」的会话和全部消息？已提交的反馈将保留快照。
            </p>
          )}
          <Actions
            close={() => setAction(null)}
            text="确认"
            disabled={action.type === 'rename' && !name.trim()}
            confirm={() => run(sessionAction)}
          />
        </Modal>
      )}
      {feedback && (
        <Modal title="AI回复反馈" close={() => setFeedback(null)}>
          <p>请问你是对哪里不满意呢？</p>
          <blockquote>{feedback.question}</blockquote>
          <label>
            问题类型
            <select
              value={category}
              onChange={(e) => setCategory(e.target.value)}
            >
              {['数据异常', '口径错误', '筛选遗漏', '图表不当', '理解偏差'].map(
                (x) => (
                  <option key={x}>{x}</option>
                ),
              )}
            </select>
          </label>
          <label>
            问题描述（可选）
            <textarea
              value={reason}
              maxLength={3000}
              onChange={(e) => setReason(e.target.value)}
            />
          </label>
          <Actions
            disabled={submitting}
            close={() => setFeedback(null)}
            text="数据有误，提交反馈"
            confirm={() => {
              setSubmitting(true)
              run(async () => {
                try {
                  await api('/feedback', 'POST', {
                    message_id: feedback.answer_id,
                    version: feedback.version,
                    reason,
                    category,
                  })
                  setFeedback(null)
                  if (session)
                    remember(await api<Detail>('/sessions/' + session.id))
                  await refreshBell()
                  notify(
                    '您的数据问题反馈已提交，我们将尽快核查，感谢反馈',
                    'success',
                  )
                } finally {
                  setSubmitting(false)
                }
              })
            }}
          />
        </Modal>
      )}
    </div>
  )
}
