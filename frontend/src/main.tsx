import { useCallback, useEffect, useState } from 'react'
import { createRoot } from 'react-dom/client'
import {
  BrowserRouter,
  NavLink,
  Navigate,
  Route,
  Routes,
  useLocation,
  useNavigate,
} from 'react-router-dom'
import {
  Activity,
  Bell,
  Bot,
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  ClipboardCheck,
  Settings,
  SlidersHorizontal,
  MessagesSquare,
  CircleUser,
  Layers,
} from 'lucide-react'
import { AppContext, Modal, api, type Identity, type Tone } from './shared'
import type { Config, FeedbackPage } from './types'
import Chat from './Chat'
import { SettingsPage, ModelsPage, ReviewPage } from './Management'
import './style.css'

async function openWorkspace() {
  const ticket = new URLSearchParams(window.location.hash.slice(1)).get(
    'access',
  )
  if (!ticket) return api<Identity>('/access/me')
  window.history.replaceState(
    null,
    '',
    window.location.pathname + window.location.search,
  )
  if (!window.isSecureContext) throw Error('请使用 HTTPS 或本机演示地址。')
  return api<Identity>('/access/exchange', 'POST', { ticket })
}

function App() {
  const location = useLocation(),
    navigate = useNavigate()
  const [identity, setIdentity] = useState<Identity>()
  const canReview = !!identity && identity.role !== 'user'
  const isAdmin = identity?.role === 'admin'
  const [cfg, setCfg] = useState<Config>(),
    [error, setError] = useState(''),
    [compact, setCompact] = useState(innerWidth < 768)
  const [groups, setGroups] = useState({
    system: location.pathname.startsWith('/system'),
    feedback: location.pathname.startsWith('/feedback'),
  })
  const [menu, setMenu] = useState(''),
    [profile, setProfile] = useState(false),
    [bell, setBell] = useState<FeedbackPage>({ total: 0, items: [] })
  const [queue, setQueue] = useState<{ s: string; t: Tone }[]>([])
  const notify = useCallback(
    (s: string, t: Tone = 'info') =>
      setQueue((q) => (q.some((x) => x.s === s) ? q : [...q, { s, t }])),
    [],
  )
  const refreshBell = useCallback(async () => {
    if (canReview) setBell(await api('/feedback?status=待处理&size=5'))
  }, [canReview])
  useEffect(() => {
    openWorkspace()
      .then(async (who) => {
        setIdentity(who)
        setCfg(await api<Config>('/config'))
      })
      .catch((e) => setError(e.message))
  }, [])
  useEffect(() => {
    void refreshBell().catch((e) => setError(e.message))
  }, [refreshBell])
  useEffect(() => {
    if (queue.length) {
      const id = setTimeout(() => setQueue((q) => q.slice(1)), 2800)
      return () => clearTimeout(id)
    }
  }, [queue[0]])
  useEffect(() => {
    const on = () => setCompact(innerWidth < 768)
    const media = matchMedia('(max-width:767px)')
    media.addEventListener('change', on)
    return () => media.removeEventListener('change', on)
  }, [])
  useEffect(() => {
    setMenu('')
    const k = location.pathname.split('/')[1]
    if (k === 'system' || k === 'feedback')
      setGroups((g) => ({ ...g, [k]: true }))
  }, [location.pathname])
  useEffect(() => {
    if (!menu) return
    const close = (e: MouseEvent) => {
      if (!(e.target as HTMLElement).closest('.right-tools')) setMenu('')
    }
    document.addEventListener('click', close)
    return () => document.removeEventListener('click', close)
  }, [menu])
  async function save(patch: Partial<Config>) {
    const next = await api<Config>('/config', 'PATCH', patch)
    setCfg(next)
    notify('配置已保存', 'success')
  }
  const path = location.pathname
  const nav = (to: string, text: string, icon: React.ReactNode) => (
    <NavLink to={to} title={text} end>
      {icon}
      <span>{text}</span>
    </NavLink>
  )
  function group(
    k: 'system' | 'feedback',
    name: string,
    icon: React.ReactNode,
    to: string,
  ) {
    return (
      <button
        className={path.startsWith('/' + k) ? 'group current' : 'group'}
        title={name}
        aria-expanded={groups[k]}
        onClick={() =>
          compact ? navigate(to) : setGroups((g) => ({ ...g, [k]: !g[k] }))
        }
      >
        {icon}
        <span>{name}</span>
        <ChevronDown className={'chev ' + (groups[k] ? 'open' : '')} />
      </button>
    )
  }
  return (
    <>
      <header className="top">
        <button className="brand" onClick={() => navigate('/ai-qa')}>
          <i>
            <Activity />
          </i>{' '}
          AI问数
        </button>
        <div className="right-tools">
          {canReview && (
            <button
              className="icon bell"
              title="消息通知"
              onClick={() => setMenu(menu === 'bell' ? '' : 'bell')}
            >
              <Bell />
              {bell.total > 0 && <b>{bell.total}</b>}
            </button>
          )}
          <button
            className="avatar"
            title="用户菜单"
            onClick={() => setMenu(menu === 'user' ? '' : 'user')}
          >
            {identity?.name.slice(0, 1) || '访'}
          </button>
          {menu === 'bell' && (
            <section className="pop top-pop">
              <strong>待处理回复校对 · {bell.total}</strong>
              {bell.items.map((f) => (
                <button
                  key={f.id}
                  onClick={() => {
                    setMenu('')
                    navigate('/feedback/review', { state: { id: f.id } })
                  }}
                >
                  {f.question}
                </button>
              ))}
              <button
                onClick={() => {
                  setMenu('')
                  navigate('/feedback/review')
                }}
              >
                查看全部反馈
              </button>
              {!bell.total && <p>暂无待处理反馈</p>}
            </section>
          )}
          {menu === 'user' && (
            <section className="pop top-pop">
              <button
                onClick={() => {
                  setMenu('')
                  setProfile(true)
                }}
              >
                <CircleUser /> 个人信息
              </button>
              <small>系统版本 v1.0.0</small>
            </section>
          )}
        </div>
      </header>
      <div className="frame">
        <aside className={'nav ' + (compact ? 'compact' : '')}>
          <nav>
            {nav('/ai-qa', '智能问数', <Bot />)}
            {isAdmin &&
              group('system', '系统管理', <Settings />, '/system/app-config')}
            {isAdmin && groups.system && !compact && (
              <div className="subs">
                {nav('/system/app-config', '应用配置', <SlidersHorizontal />)}
                {nav('/system/model', '模型配置', <Layers />)}
              </div>
            )}
            {canReview &&
              group(
                'feedback',
                '反馈管理',
                <MessagesSquare />,
                '/feedback/review',
              )}
            {canReview && groups.feedback && !compact && (
              <div className="subs">
                {nav('/feedback/review', '回复校对', <ClipboardCheck />)}
              </div>
            )}
          </nav>
          <button
            className="nav-toggle"
            title={compact ? '展开主导航' : '收起主导航'}
            onClick={() => setCompact(!compact)}
          >
            {compact ? <ChevronRight /> : <ChevronLeft />}
          </button>
        </aside>
        <main>
          {cfg && identity ? (
            <AppContext.Provider
              value={{
                cfg,
                identity,
                save,
                notify,
                refreshBell,
                collapse: () => setCompact(true),
              }}
            >
              <Routes>
                <Route path="/ai-qa" element={<Chat />} />
                <Route
                  path="/system/app-config"
                  element={
                    isAdmin ? (
                      <SettingsPage />
                    ) : (
                      <Navigate to="/ai-qa" replace />
                    )
                  }
                />
                <Route
                  path="/system/model"
                  element={
                    isAdmin ? <ModelsPage /> : <Navigate to="/ai-qa" replace />
                  }
                />
                <Route
                  path="/feedback/review"
                  element={
                    canReview ? (
                      <ReviewPage />
                    ) : (
                      <Navigate to="/ai-qa" replace />
                    )
                  }
                />
                <Route path="*" element={<Navigate to="/ai-qa" replace />} />
              </Routes>
            </AppContext.Provider>
          ) : (
            <section className="admin">
              <h2>{error || '正在连接数据服务…'}</h2>
              {error && (
                <button onClick={() => window.location.reload()}>重试</button>
              )}
            </section>
          )}
        </main>
      </div>
      {profile && (
        <Modal title="个人信息" close={() => setProfile(false)}>
          <p>
            当前身份为{identity?.name || '访客'}。此工作区使用免登录演示链接。
          </p>
          <small>AI问数 v1.0.0</small>
        </Modal>
      )}
      {queue[0] && (
        <div role="status" className={'toast ' + queue[0].t}>
          {queue[0].s}
        </div>
      )}
    </>
  )
}
createRoot(document.getElementById('root')!).render(
  <BrowserRouter>
    <App />
  </BrowserRouter>,
)
