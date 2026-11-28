import { ChevronDown, ChevronRight, History } from 'lucide-react'
import { formatHistoryTime, sessionLabel } from './historyFormat'

export default function SessionHistory({
  expanded,
  onToggle,
  sessions,
  loading,
  error,
  activeId,
  onSelect,
  onRefresh,
  onLoadMore,
  hasMore,
}) {
  const count = hasMore ? `${sessions.length}+` : sessions.length
  return (
    <section className="history-nav" aria-label="历史对话">
      <button
        type="button"
        className={`nav-item history-toggle${expanded ? ' expanded' : ''}`}
        aria-expanded={expanded}
        aria-controls="history-session-list"
        onClick={onToggle}
      >
        <span>
          <History size={18} />
          历史对话
        </span>
        <span className="history-toggle-end">
          {sessions.length > 0 && <span className="history-count">{count}</span>}
          {expanded ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
        </span>
      </button>
      {expanded && (
        <div className="history-list" id="history-session-list">
          <div className="history-list-head">
            <span>共 {count} 次咨询</span>
            <button type="button" onClick={onRefresh} disabled={loading}>
              刷新
            </button>
          </div>
          {error && (
            <p className="history-error" role="alert">
              {error}
              <button type="button" onClick={onRefresh}>
                重试
              </button>
            </p>
          )}
          {loading && sessions.length === 0 && <p className="history-empty">正在读取历史对话…</p>}
          {!loading && !error && sessions.length === 0 && (
            <p className="history-empty">还没有历史对话</p>
          )}
          <ul className="history-items">
            {sessions.map((session) => (
              <li key={session.session_id}>
                <button
                  type="button"
                  className={`history-item${activeId === session.session_id ? ' active' : ''}`}
                  title={sessionLabel(session)}
                  aria-current={activeId === session.session_id ? 'true' : undefined}
                  onClick={() => onSelect(session)}
                >
                  <span className="history-item-title">{sessionLabel(session)}</span>
                  <span className="history-item-meta">
                    <time dateTime={session.last_activity || session.created_at}>
                      {formatHistoryTime(session.last_activity || session.created_at)}
                    </time>
                    <span>{session.message_count ?? 0} 条消息</span>
                  </span>
                </button>
              </li>
            ))}
          </ul>
          {hasMore && (
            <button type="button" className="history-more" onClick={onLoadMore} disabled={loading}>
              {loading ? '加载中…' : '加载更多'}
            </button>
          )}
        </div>
      )}
    </section>
  )
}
