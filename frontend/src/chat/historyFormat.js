import { parseTimestamp } from '../shared/format.js'

// The server supplies the title; keep a readable fallback for older records.
export function sessionLabel(session) {
  const title = typeof session?.title === 'string' ? session.title.trim() : ''
  return title || '未命名咨询'
}

function sameDay(left, right) {
  return (
    left.getFullYear() === right.getFullYear() &&
    left.getMonth() === right.getMonth() &&
    left.getDate() === right.getDate()
  )
}

export function formatHistoryTime(value, now = new Date()) {
  const date = parseTimestamp(value)
  if (!date) return ''
  const time = `${String(date.getHours()).padStart(2, '0')}:${String(date.getMinutes()).padStart(2, '0')}`
  const yesterday = new Date(now)
  yesterday.setDate(yesterday.getDate() - 1)
  if (sameDay(date, now)) return `今天 ${time}`
  if (sameDay(date, yesterday)) return `昨天 ${time}`
  const month = `${date.getMonth() + 1}月${date.getDate()}日`
  return date.getFullYear() === now.getFullYear() ? month : `${date.getFullYear()}年${month}`
}
