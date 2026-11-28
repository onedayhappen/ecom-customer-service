import { ArrowLeft } from 'lucide-react'
import Transcript from './Transcript'
import { useHistoryTranscript } from './useHistoryTranscript'
import { sessionLabel } from './historyFormat'
import { formatDateTime } from '../shared/format.js'

export default function HistoryConversation({ session, onBack }) {
  const { messages, loading, error, hasOlder, loadOlder } = useHistoryTranscript(session.session_id)
  return (
    <main className="support-shell customer-shell history-shell">
      <header className="support-top">
        <div>
          <small>历史对话 · 只读记录</small>
          <h1 title={sessionLabel(session)}>{sessionLabel(session)}</h1>
          <p className="history-summary">
            开始于 {formatDateTime(session.created_at)} · 共 {session.message_count ?? 0} 条消息
          </p>
        </div>
        <div className="support-toolbar">
          <button type="button" onClick={onBack}>
            <ArrowLeft size={16} />
            返回当前咨询
          </button>
        </div>
      </header>
      <section className="support-detail">
        {error && (
          <div className="support-alert" role="alert">
            {error}
          </div>
        )}
        {loading && messages.length === 0 && <p className="support-muted">正在读取历史对话…</p>}
        <Transcript
          messages={messages}
          sessionId={session.session_id}
          customerView
          showEmptyState={!loading && !error}
          hasOlder={hasOlder}
          loadingHistory={loading}
          loadOlder={loadOlder}
        />
        <p className="history-footnote">这是历史会话记录，如需继续咨询请返回当前对话。</p>
      </section>
    </main>
  )
}
