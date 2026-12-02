import { useEffect, useState } from 'react'
import { useLocation, useNavigate } from 'react-router-dom'
import {
  AudioLines,
  Mic,
  Settings,
  MessagesSquare,
  Sparkles,
  Cpu,
  Zap,
  Plus,
  X,
  Pencil,
  Trash2,
  ChevronRight,
  Search,
} from 'lucide-react'
import {
  Actions,
  Modal,
  api,
  stamp,
  useApp,
  useDebounce,
  useRun,
} from './shared'
import { Result } from './Answer'
import type { Config, Feedback, FeedbackPage, Model } from './types'

function Crumbs({ names }: { names: string[] }) {
  return (
    <div className="crumb">
      {names.map((s, i) => (
        <span key={s}>
          {i > 0 && <ChevronRight />}
          {s}
        </span>
      ))}
    </div>
  )
}
const cards = [
  ['greeting', '对话开场白', '设置欢迎文案和开场问题。', MessagesSquare],
  ['suggest', '下一步问题建议', '根据本轮查询结果生成延伸问题。', Sparkles],
  ['tts', '文字转语音', '朗读回复中的数据发现和统计。', AudioLines],
  ['stt', '语音转文字', '使用麦克风输入中文问题。', Mic],
  ['model', '模型配置', '选择用于经营分析的问数模型。', Cpu],
  ['hot', '常问设置', '按提问频次推荐常问问题。', Zap],
] as const
export function SettingsPage() {
  const { cfg, save } = useApp(),
    run = useRun(),
    navigate = useNavigate()
  const [modal, set] = useState(''),
    [intro, setIntro] = useState(''),
    [qs, setQs] = useState<string[]>([]),
    [n, setN] = useState('3'),
    [busy, lock] = useState(false)
  function open(key: string) {
    if (key === 'model') {
      navigate('/system/model')
      return
    }
    set(key)
    setIntro(cfg.intro)
    setQs([...cfg.starters])
    setN(String(cfg.threshold))
  }
  function submit(patch: Partial<Config>, close = false) {
    if (busy) return
    lock(true)
    run(async () => {
      try {
        await save(patch)
        if (close) set('')
      } finally {
        lock(false)
      }
    })
  }
  return (
    <section className="admin">
      <Crumbs names={['系统管理', '应用配置']} />
      <h1>应用配置</h1>
      <p>以下设置对整个工作区生效。功能开关在切换后立即保存。</p>
      <TermsEditor />
      <div className="config-grid">
        {cards.map(([k, name, desc, Icon], i) => (
          <article className="config-card" key={k}>
            <i className={'tile tint' + i}>
              <Icon />
            </i>
            <div>
              <h3>{name}</h3>
              <p>
                {desc}
                {k === 'model' && ' 切换后对整个工作区的新查询生效。'}
              </p>
            </div>
            <div className="card-controls">
              {['greeting', 'model', 'hot'].includes(k) && (
                <button
                  className="icon"
                  title={name + '设置'}
                  onClick={() => open(k)}
                >
                  <Settings />
                </button>
              )}
              <button
                className={'switch ' + (cfg[k] ? 'on' : '')}
                aria-label={name}
                role="switch"
                aria-checked={cfg[k]}
                disabled={busy}
                onClick={() => submit({ [k]: !cfg[k] })}
              >
                <b />
              </button>
            </div>
          </article>
        ))}
      </div>
      {modal && (
        <Modal
          title={modal === 'hot' ? '常问设置' : '对话开场白配置'}
          close={() => set('')}
        >
          {modal === 'hot' ? (
            <label>
              问题频次阈值
              <input
                type="number"
                min="1"
                value={n}
                onChange={(e) => setN(e.target.value)}
              />
              <small>达到该次数的问题将出现在「常问」中。</small>
            </label>
          ) : (
            <>
              <label>
                开场白文案
                <textarea
                  value={intro}
                  maxLength={4000}
                  onChange={(e) => setIntro(e.target.value)}
                />
              </label>
              <div className="row between">
                <strong>开场问题 · {qs.length}/10</strong>
                <button
                  disabled={qs.length >= 10}
                  onClick={() => setQs([...qs, ''])}
                >
                  <Plus />
                  添加开场问题
                </button>
              </div>
              {qs.map((q, i) => (
                <div className="row" key={i}>
                  <input
                    aria-label={'开场问题 ' + (i + 1)}
                    maxLength={100}
                    value={q}
                    onChange={(e) =>
                      setQs(
                        qs.map((old, j) => (i === j ? e.target.value : old)),
                      )
                    }
                  />
                  <button
                    title="删除问题"
                    onClick={() => setQs(qs.filter((_, j) => i !== j))}
                  >
                    <X />
                  </button>
                </div>
              ))}
            </>
          )}
          <Actions
            close={() => set('')}
            confirm={() =>
              submit(
                modal === 'hot'
                  ? { threshold: Number(n) }
                  : { intro, starters: qs },
                true,
              )
            }
            disabled={
              busy ||
              (modal === 'hot'
                ? !/^\d+$/.test(n) || Number(n) < 1
                : !intro.trim())
            }
          />
        </Modal>
      )}
    </section>
  )
}
function TermsEditor() {
  const run = useRun()
  const [items, setItems] = useState<{ term: string; meaning: string }[]>([])
  const [term, setTerm] = useState('')
  const [meaning, setMeaning] = useState('')
  async function refresh() {
    setItems(await api('/terms'))
  }
  useEffect(() => {
    run(refresh)
  }, [])
  return (
    <details className="box">
      <summary>业务术语与同义词</summary>
      {items.map((item) => (
        <div className="row" key={item.term}>
          <button
            onClick={() => {
              setTerm(item.term)
              setMeaning(item.meaning)
            }}
          >
            {item.term} → {item.meaning}
          </button>
          <button
            onClick={() =>
              run(async () => {
                await api('/terms/' + encodeURIComponent(item.term), 'DELETE')
                await refresh()
              })
            }
          >
            移除
          </button>
        </div>
      ))}
      <label>
        业务术语
        <input
          value={term}
          maxLength={80}
          onChange={(e) => setTerm(e.target.value)}
        />
      </label>
      <label>
        查询时展开为
        <input
          value={meaning}
          maxLength={400}
          onChange={(e) => setMeaning(e.target.value)}
          placeholder="例如：已计收收入"
        />
      </label>
      <button
        disabled={!term.trim() || !meaning.trim()}
        onClick={() =>
          run(async () => {
            await api('/terms', 'PUT', { term, meaning })
            await refresh()
            setTerm('')
            setMeaning('')
          })
        }
      >
        保存术语
      </button>
    </details>
  )
}
function ModelForm({
  model,
  close,
  done,
}: {
  model?: Model
  close: () => void
  done: () => Promise<void>
}) {
  const [base, setBase] = useState(model?.base_url || ''),
    [key, setKey] = useState(''),
    [name, setName] = useState(model?.model_name || ''),
    [proof, setProof] = useState(''),
    [status, setStatus] = useState(''),
    [busy, setBusy] = useState(false)
  const form = {
    existing_id: model?.id,
    base_url: base,
    api_key: key,
    model_name: name,
  }
  function change(set: (s: string) => void, v: string) {
    set(v)
    setProof('')
    setStatus('')
  }
  async function act(test: boolean) {
    setBusy(true)
    try {
      if (test) {
        const r = await api<{ proof: string; latency_ms: number }>(
          '/models/test',
          'POST',
          form,
        )
        setProof(r.proof)
        setStatus('连接成功 · ' + r.latency_ms + ' ms')
      } else {
        await api(
          '/models' + (model ? '/' + model.id : ''),
          model ? 'PUT' : 'POST',
          { ...form, proof },
        )
        await done()
        close()
      }
    } catch (e) {
      setProof('')
      setStatus((e as Error).message)
    } finally {
      setBusy(false)
    }
  }
  return (
    <Modal title={model ? '编辑模型' : '新增模型'} close={close}>
      <fieldset disabled={busy}>
        <label>
          Base URL（Chat Completions 兼容服务）
          <input
            placeholder="https://…/v1"
            value={base}
            onChange={(e) => change(setBase, e.target.value)}
          />
        </label>
        <label>
          API Key
          <input
            type="password"
            autoComplete="new-password"
            placeholder={
              model?.key_mask ? '留空沿用当前服务密钥' : '输入 API Key'
            }
            value={key}
            onChange={(e) => change(setKey, e.target.value)}
          />
        </label>
        <label>
          Model Name
          <input
            value={name}
            onChange={(e) => change(setName, e.target.value)}
          />
        </label>
      </fieldset>
      <p role="status">{busy ? '正在请求模型服务…' : status}</p>
      <footer className="actions">
        <button
          disabled={busy || !base || !name || (!key && !model?.key_mask)}
          onClick={() => act(true)}
        >
          测试连接
        </button>
        <button onClick={close}>取消</button>
        <button
          className="primary"
          disabled={!proof || busy}
          onClick={() => act(false)}
        >
          {model ? '保存' : '添加'}
        </button>
      </footer>
    </Modal>
  )
}
export function ModelsPage() {
  const [list, setList] = useState<Model[]>([]),
    [selected, setSelected] = useState(''),
    [edit, setEdit] = useState<Model | 'new' | null>(null),
    [del, setDel] = useState<Model | null>(null),
    [activation, setActivation] = useState<Model | null>(null),
    run = useRun(),
    { notify } = useApp()
  function activate(id: string) {
    run(async () => {
      await api('/models/' + id + '/activate', 'POST')
      setActivation(null)
      await load()
      notify('模型配置已保存', 'success')
    })
  }
  async function load() {
    const r = await api<Model[]>('/models')
    setList(r)
    setSelected(r.find((i) => i.is_active)?.id || 'local')
  }
  useEffect(() => {
    run(load)
  }, [])
  return (
    <section className="admin">
      <Crumbs names={['系统管理', '模型配置']} />
      <h1>模型配置</h1>
      <article className="box">
        <h3>智能问数模型</h3>
        <p>用于智能问数、经营指标问答、台账数据分析</p>
        <div className="row">
          <select
            aria-label="智能问数模型"
            value={selected}
            onChange={(e) =>
              e.target.value === 'new'
                ? setEdit('new')
                : setSelected(e.target.value)
            }
          >
            {list.map((m) => (
              <option key={m.id} value={m.id}>
                {m.name}
                {m.id !== 'local' && !m.key_mask ? ' · 待配置' : ''}
              </option>
            ))}
            <option value="new">── 新增模型 ──</option>
          </select>
          <button
            className="primary"
            onClick={() => {
              const model = list.find((m) => m.id === selected)
              if (model && model.id !== 'local' && !model.is_active)
                setActivation(model)
              else activate(selected)
            }}
          >
            保存配置
          </button>
        </div>
        {selected !== list.find((m) => m.is_active)?.id && (
          <p>
            保存后，工作区的新查询将使用「
            {list.find((m) => m.id === selected)?.name}」。
          </p>
        )}
      </article>
      <article className="box">
        <div className="row between">
          <h3>模型列表</h3>
          <button onClick={() => setEdit('new')}>
            <Plus />
            新增模型
          </button>
        </div>
        {list.map((m) => (
          <div className="model-row" key={m.id}>
            <Cpu />
            <div>
              <strong>{m.name}</strong>
              <small>
                {m.base_url || '离线经营数据查询'} {m.key_mask}
              </small>
            </div>
            {!!m.is_active && <span className="tag good">已启用</span>}
            {m.id !== 'local' && (
              <button
                className="icon"
                title={'编辑 ' + m.name}
                onClick={() => setEdit(m)}
              >
                <Pencil />
              </button>
            )}
            {!m.is_default && (
              <button
                className="icon"
                title={'删除 ' + m.name}
                onClick={() => setDel(m)}
              >
                <Trash2 />
              </button>
            )}
          </div>
        ))}
      </article>
      {edit && (
        <ModelForm
          model={edit === 'new' ? undefined : edit}
          close={() => setEdit(null)}
          done={load}
        />
      )}
      {activation && (
        <Modal title="启用在线模型" close={() => setActivation(null)}>
          <p>
            此工作区后续查询可将问题、近期会话和经营数据样例发送至{' '}
            {activation.base_url}。
          </p>
          <Actions
            close={() => setActivation(null)}
            confirm={() => activate(activation.id)}
            text="确认启用"
          />
        </Modal>
      )}
      {del && (
        <Modal title="删除模型" close={() => setDel(null)}>
          <p>确认删除「{del.name}」？若已启用，将切换到本地演示引擎。</p>
          <Actions
            close={() => setDel(null)}
            text="删除"
            confirm={() =>
              run(async () => {
                await api('/models/' + del.id, 'DELETE')
                setDel(null)
                await load()
              })
            }
          />
        </Modal>
      )}
    </section>
  )
}
export function ReviewPage() {
  const { refreshBell, notify, identity } = useApp(),
    run = useRun(),
    loc = useLocation(),
    navigate = useNavigate()
  const [query, setQuery] = useState(''),
    [user, setUser] = useState(''),
    [status, setStatus] = useState(''),
    [page, setPage] = useState(1),
    [size, setSize] = useState(10),
    [ver, refresh] = useState(0)
  const [res, setRes] = useState<FeedbackPage>({ total: 0, items: [] }),
    [selected, select] = useState<Feedback | null>(null),
    [mark, setMark] = useState(''),
    [state, setState] = useState(''),
    [busy, lock] = useState(false)
  const filters = useDebounce(
    JSON.stringify([query, user, status, size, page, ver]),
  )
  const [category, setCategory] = useState('数据异常')
  const [sql, setSql] = useState('')
  const [logic, setLogic] = useState('')
  type Preview = {
    columns: string[]
    rows: (string | number | null)[][]
    total: number
  }
  const [verification, setVerification] = useState<{
    feedbackId: string
    sql: string
    logic: string
    result: Preview
  } | null>(null)
  const preview =
    verification &&
    verification.feedbackId === selected?.id &&
    verification.sql === sql &&
    verification.logic === logic
      ? verification.result
      : null
  function open(f: Feedback) {
    setSql(f.proposal?.sql ?? f.sql_snapshot)
    setLogic(f.proposal?.logic ?? f.remark)
    setCategory(f.proposal?.category || f.category || '数据异常')
    setVerification(null)
    select(f)
    setMark(f.remark)
    setState(f.status)
  }
  useEffect(() => {
    let alive = true
    const [q, u, s, n, p] = JSON.parse(filters)
    run(async () => {
      const params = new URLSearchParams({ q, user: u, size: n, page: p })
      if (s) params.set('status', s)
      const r = await api<FeedbackPage>('/feedback?' + params)
      if (alive) setRes(r)
    })
    return () => {
      alive = false
    }
  }, [filters])
  useEffect(() => {
    const id = loc.state?.id
    if (id) {
      let alive = true
      run(async () => {
        const r = await api<Feedback>('/feedback/' + id)
        if (alive) open(r)
      })
      return () => {
        alive = false
      }
    }
  }, [loc.key])
  const pages = Math.max(1, Math.ceil(res.total / size))
  useEffect(() => {
    if (page > pages) setPage(pages)
  }, [pages])
  return (
    <section className="admin">
      <Crumbs names={['反馈管理', '回复校对']} />
      <h1>回复校对</h1>
      <p>此列表为用户标注 AI 回复数据有误的信息数据。</p>
      <article className="box">
        <div className="filters">
          <Search />
          <input
            placeholder="搜索问题..."
            value={query}
            onChange={(e) => {
              setQuery(e.target.value)
              setPage(1)
            }}
          />
          <input
            placeholder="搜索用户..."
            value={user}
            onChange={(e) => {
              setUser(e.target.value)
              setPage(1)
            }}
          />
          <select
            aria-label="处理状态筛选"
            value={status}
            onChange={(e) => {
              setStatus(e.target.value)
              setPage(1)
            }}
          >
            <option value="">全部状态</option>
            <option>待处理</option>
            <option>已处理</option>
          </select>
          <small>共 {res.total} 条</small>
        </div>
        <div className="table-wrap">
          <table className="review-table">
            <thead>
              <tr>
                {['序号', '用户', '问题', '反馈时间', '状态', '操作'].map(
                  (s) => (
                    <th key={s}>{s}</th>
                  ),
                )}
              </tr>
            </thead>
            <tbody>
              {res.items.map((f, i) => (
                <tr key={f.id}>
                  <td>{(page - 1) * size + i + 1}</td>
                  <td>{f.user_name}</td>
                  <td>{f.question}</td>
                  <td>{stamp(f.created_at)}</td>
                  <td>
                    <span
                      className={
                        'tag ' + (f.status === '已处理' ? 'good' : 'pending')
                      }
                    >
                      {f.status}
                    </span>
                  </td>
                  <td>
                    <button
                      onClick={() =>
                        navigate(loc.pathname, {
                          replace: true,
                          state: { id: f.id },
                        })
                      }
                    >
                      处理
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          {res.total === 0 && <p className="empty">暂无反馈数据</p>}
        </div>
        <footer className="pagination">
          <span>共 {res.total} 条</span>
          <select
            aria-label="每页条数"
            value={size}
            onChange={(e) => {
              setSize(+e.target.value)
              setPage(1)
            }}
          >
            {[5, 10, 20].map((n) => (
              <option value={n} key={n}>
                {n} 条/页
              </option>
            ))}
          </select>
          <button disabled={page <= 1} onClick={() => setPage(page - 1)}>
            上一页
          </button>
          <select
            aria-label="页码"
            value={page}
            onChange={(e) => setPage(+e.target.value)}
          >
            {Array.from(
              new Set([1, page - 2, page - 1, page, page + 1, page + 2, pages]),
            )
              .filter((n) => n >= 1 && n <= pages)
              .map((n) => (
                <option key={n}>{n}</option>
              ))}
          </select>
          <button disabled={page >= pages} onClick={() => setPage(page + 1)}>
            下一页
          </button>
        </footer>
      </article>
      {selected && (
        <Modal wide title="处理反馈" close={() => select(null)}>
          <div className="review-cols">
            <div className="snapshot">
              <strong>用户提问</strong>
              <p>{selected.question}</p>
              <strong>反馈说明</strong>
              <p>{selected.reason || '数据有误'}</p>
              <strong>AI 回复</strong>
              <Result a={selected.ai_reply_snapshot} />
              {selected.sql_snapshot && (
                <details>
                  <summary>复核与修正 SQL</summary>
                  {selected.proposal && (
                    <p>
                      {selected.proposal.author}{' '}
                      已提交此修正，等待另一位校对人员复核。
                    </p>
                  )}
                  <label>
                    只读查询
                    <textarea
                      value={sql}
                      onChange={(e) => {
                        setSql(e.target.value)
                        setVerification(null)
                      }}
                    />
                  </label>
                  <label>
                    核准口径
                    <input
                      value={logic}
                      onChange={(e) => {
                        setLogic(e.target.value)
                        setVerification(null)
                      }}
                    />
                  </label>
                  <button
                    disabled={busy || !logic.trim() || !sql.trim()}
                    onClick={() =>
                      run(async () => {
                        lock(true)
                        try {
                          const result = await api<Preview>(
                            '/feedback/' + selected.id + '/verify',
                            'POST',
                            { sql, logic },
                          )
                          setVerification({
                            feedbackId: selected.id,
                            sql,
                            logic,
                            result,
                          })
                        } finally {
                          lock(false)
                        }
                      })
                    }
                  >
                    验证查询
                  </button>
                  {preview && (
                    <>
                      <p>命中 {preview.total} 条，预览前 10 条</p>
                      <div className="table-wrap">
                        <table>
                          <thead>
                            <tr>
                              {preview.columns.map((c, i) => (
                                <th key={i}>{c}</th>
                              ))}
                            </tr>
                          </thead>
                          <tbody>
                            {preview.rows.map((row, i) => (
                              <tr key={i}>
                                {row.map((v, j) => (
                                  <td key={j}>{v ?? '—'}</td>
                                ))}
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                    </>
                  )}
                  <button
                    disabled={
                      busy ||
                      !preview ||
                      (selected.proposal?.author === identity.name &&
                        selected.proposal.sql === sql &&
                        selected.proposal.logic === logic &&
                        selected.proposal.category === category)
                    }
                    onClick={() =>
                      run(async () => {
                        lock(true)
                        try {
                          const publication = await api<{
                            publication: string
                          }>('/feedback/' + selected.id + '/verify', 'POST', {
                            sql,
                            logic,
                            publish: true,
                            category,
                          })
                          select(null)
                          refresh((v) => v + 1)
                          await refreshBell()
                          notify(
                            publication.publication === 'pending'
                              ? '修正已提交，等待另一位校对人员复核。'
                              : '已发布双方核准的口径。',
                            'success',
                          )
                        } finally {
                          lock(false)
                        }
                      })
                    }
                  >
                    {selected.proposal &&
                    selected.proposal.sql === sql &&
                    selected.proposal.logic === logic &&
                    selected.proposal.category === category
                      ? '复核并发布'
                      : '提交双人复核'}
                  </button>
                </details>
              )}
            </div>
            <div>
              <label>
                错误分类
                <select
                  value={category}
                  onChange={(e) => setCategory(e.target.value)}
                >
                  {[
                    '数据异常',
                    '口径错误',
                    '筛选遗漏',
                    '图表不当',
                    '理解偏差',
                  ].map((x) => (
                    <option key={x}>{x}</option>
                  ))}
                </select>
              </label>
              <label>
                处理状态
                <select
                  aria-label="处理状态"
                  value={state}
                  onChange={(e) => setState(e.target.value)}
                >
                  <option>待处理</option>
                  <option>已处理</option>
                </select>
              </label>
              <label>
                处理备注
                <textarea
                  value={mark}
                  maxLength={5000}
                  onChange={(e) => setMark(e.target.value)}
                />
              </label>
            </div>
          </div>
          <Actions
            disabled={busy}
            close={() => select(null)}
            text="确认"
            confirm={() => {
              lock(true)
              run(async () => {
                try {
                  await api('/feedback/' + selected.id, 'PATCH', {
                    status: state,
                    remark: mark,
                    category,
                  })
                  refresh((v) => v + 1)
                  select(null)
                  await refreshBell()
                  notify('处理结果已保存', 'success')
                } finally {
                  lock(false)
                }
              })
            }}
          />
        </Modal>
      )}
    </section>
  )
}
