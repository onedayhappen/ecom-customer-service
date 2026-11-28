import { useCallback, useEffect, useRef, useState } from 'react'
import { request } from '../api/client'

const PAGE_SIZE = 50

// Lists every session of the signed-in user, newest activity first.
export function useSessionHistory() {
  const [sessions, setSessions] = useState([])
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const [nextOffset, setNextOffset] = useState(null)
  const [revision, setRevision] = useState(0)
  const loadingMore = useRef(false)

  const refresh = useCallback(() => setRevision((value) => value + 1), [])

  useEffect(() => {
    let cancelled = false
    const controller = new AbortController()
    setLoading(true)
    setError('')
    request(`/api/v1/sessions?limit=${PAGE_SIZE}`, { signal: controller.signal })
      .then((data) => {
        if (cancelled) return
        setSessions(Array.isArray(data?.sessions) ? data.sessions : [])
        setNextOffset(data?.next_offset ?? null)
      })
      .catch((e) => {
        if (!cancelled) setError(e.message)
      })
      .finally(() => {
        if (!cancelled) setLoading(false)
      })
    return () => {
      cancelled = true
      controller.abort()
    }
  }, [revision])

  const loadMore = useCallback(async () => {
    if (nextOffset == null || loadingMore.current) return
    loadingMore.current = true
    setLoading(true)
    try {
      const data = await request(`/api/v1/sessions?limit=${PAGE_SIZE}&offset=${nextOffset}`)
      setSessions((previous) => {
        const known = new Set(previous.map((item) => item.session_id))
        return [...previous, ...(data.sessions || []).filter((item) => !known.has(item.session_id))]
      })
      setNextOffset(data.next_offset ?? null)
      setError('')
    } catch (e) {
      setError(e.message)
    } finally {
      loadingMore.current = false
      setLoading(false)
    }
  }, [nextOffset])

  return { sessions, loading, error, nextOffset, refresh, loadMore }
}
