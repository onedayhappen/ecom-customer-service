import { useState } from 'react'
import { Bot, ChevronRight, Headphones, LogOut, Package, Ticket, UserRound } from 'lucide-react'
import TaskConversation from './TaskConversation'
import CustomerProfile from './CustomerProfile'
import { useCustomerProfile } from './commerce/useCustomerProfile'
import CommerceList from './commerce/CommerceList'
import FilterTabs from './commerce/FilterTabs'
import { orderTabs, couponTabs } from './commerce/constants'
import SessionHistory from './chat/SessionHistory'
import HistoryConversation from './chat/HistoryConversation'
import { useSessionHistory } from './chat/useSessionHistory'

const sections = [
  { id: 'profile', label: '个人信息', icon: UserRound },
  { id: 'chat', label: '咨询客服', icon: Headphones },
  { id: 'orders', label: '订单列表', icon: Package },
  { id: 'coupons', label: '优惠券列表', icon: Ticket },
]
export default function CustomerWorkspace({ identity, onLogout, onStaff }) {
  const account = useCustomerProfile()
  const [section, setSection] = useState('chat')
  const [orderStatus, setOrderStatus] = useState('all')
  const [couponType, setCouponType] = useState('all')
  const [historyOpen, setHistoryOpen] = useState(false)
  const [historySession, setHistorySession] = useState(null)
  const [historyVisit, setHistoryVisit] = useState(0)
  const history = useSessionHistory()

  function selectSection(id) {
    setSection(id)
    // A session started since the last visit may already have its first message.
    history.refresh()
  }
  function toggleHistory() {
    setHistoryOpen((previous) => {
      if (!previous) history.refresh()
      return !previous
    })
  }
  function openHistory(session) {
    setHistorySession(session)
    // Re-opening the same conversation reloads its transcript.
    setHistoryVisit((previous) => previous + 1)
    setSection('history')
  }
  const chatLayout = section === 'chat' || section === 'history'
  return (
    <div className={`app-shell customer-workspace${chatLayout ? ' chat-active' : ''}`}>
      <aside className="sidebar customer-sidebar">
        <div className="sidebar-brand">
          <span className="brand-mark small">
            <Bot size={22} />
          </span>
          优优客服
        </div>
        <nav className="customer-nav" aria-label="客户服务导航">
          {sections.map(({ id, label, icon: Icon }) => (
            <button
              key={id}
              className={`nav-item ${section === id ? 'active' : ''}`}
              aria-current={section === id ? 'page' : undefined}
              onClick={() => selectSection(id)}
            >
              <span>
                <Icon size={18} />
                {label}
              </span>
              <ChevronRight size={14} />
            </button>
          ))}
        </nav>
        <SessionHistory
          expanded={historyOpen}
          onToggle={toggleHistory}
          sessions={history.sessions}
          loading={history.loading}
          error={history.error}
          hasMore={history.nextOffset !== null}
          activeId={section === 'history' ? historySession?.session_id : null}
          onSelect={openHistory}
          onRefresh={history.refresh}
          onLoadMore={history.loadMore}
        />
        <div className="sidebar-bottom">
          {identity.role !== 'customer' && (
            <button className="side-action" onClick={onStaff}>
              <Headphones size={17} />
              客服工作台
            </button>
          )}
          <button className="side-action" onClick={onLogout}>
            <LogOut size={17} />
            退出
          </button>
          <div className="profile">
            <span className="profile-avatar">
              <UserRound size={17} />
            </span>
            <span>
              <strong>{account.profile?.username || identity.username || '我的账号'}</strong>
            </span>
          </div>
        </div>
      </aside>
      <div className="customer-content">
        {section === 'profile' && <CustomerProfile {...account} />}
        <div className="customer-chat" hidden={section !== 'chat'}>
          <TaskConversation identity={identity} />
        </div>
        {section === 'history' && historySession && (
          <div className="customer-chat">
            <HistoryConversation
              key={`${historySession.session_id}:${historyVisit}`}
              session={historySession}
              onBack={() => selectSection('chat')}
            />
          </div>
        )}
        {section === 'orders' && (
          <main className="commerce-page" aria-label="我的订单">
            <FilterTabs
              label="订单状态"
              tabs={orderTabs}
              value={orderStatus}
              onChange={setOrderStatus}
            />
            <CommerceList key={orderStatus} kind="orders" status={orderStatus} />
          </main>
        )}
        {section === 'coupons' && (
          <main className="commerce-page" aria-label="我的优惠">
            <FilterTabs
              label="优惠券类型"
              tabs={couponTabs}
              value={couponType}
              onChange={setCouponType}
            />
            <CommerceList key={`coupons-${couponType}`} kind="coupons" couponType={couponType} />
          </main>
        )}
      </div>
    </div>
  )
}
