import { useCallback, useEffect, useRef, useState } from 'react'
import { request } from '../api/client'
import { mergeMessages } from '../conversationState'

const PAGE_SIZE = 100

// Read-only transcript: no support-state write and no live SSE subscription.
export function useHistoryTranscript(sessionId) {
  const [messages, setMessages] = useState([])
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const [nextBefore, setNextBefore] = useState(null)
  const activeId = useRef(sessionId)
  const busy = useRef(false)
  const olderCursor = useRef(null)

  const load = useCallback(async (sid, before, replace) => {
    if (busy.current) return
    busy.current = true
    setLoading(true)
    try {
      const query = `?limit=${PAGE_SIZE}${before ? `&before=${before}` : ''}`
      const data = await request(`/api/v1/sessions/${encodeURIComponent(sid)}/transcript${query}`)
      if (activeId.current !== sid) return
      setMessages((previous) => mergeMessages(replace ? [] : previous, data.events || []))
      olderCursor.current = data.next_before ?? null
      setNextBefore(olderCursor.current)
      setError('')
    } catch (e) {
      if (activeId.current === sid) setError(e.message)
    } finally {
      busy.current = false
      if (activeId.current === sid) setLoading(false)
    }
  }, [])

  useEffect(() => {
    activeId.current = sessionId
    busy.current = false
    olderCursor.current = null
    setMessages([])
    setNextBefore(null)
    setError('')
    setLoading(false)
    if (sessionId) load(sessionId, null, true)
    return () => {
      activeId.current = null
    }
  }, [sessionId, load])

  const loadOlder = useCallback(() => {
    if (activeId.current && olderCursor.current != null) {
      load(activeId.current, olderCursor.current, false)
    }
  }, [load])

  return { messages, loading, error, hasOlder: nextBefore !== null, loadOlder }
}
