import test from 'node:test'
import assert from 'node:assert/strict'
import { sessionLabel, formatHistoryTime } from '../src/chat/historyFormat.js'

test('sessionLabel keeps the server title and covers missing ones', () => {
  assert.equal(sessionLabel({ title: '我的订单到哪了？' }), '我的订单到哪了？')
  assert.equal(sessionLabel({ title: '   ' }), '未命名咨询')
  assert.equal(sessionLabel(null), '未命名咨询')
})

test('formatHistoryTime labels today, yesterday and older days in local time', () => {
  const now = new Date(2026, 10, 7, 17, 30)
  const iso = (...parts) => new Date(...parts).toISOString()
  assert.equal(formatHistoryTime(iso(2026, 10, 7, 9, 15), now), '今天 09:15')
  assert.equal(formatHistoryTime(iso(2026, 10, 6, 20, 5), now), '昨天 20:05')
  assert.equal(formatHistoryTime(iso(2026, 4, 2, 8, 0), now), '5月2日')
  assert.equal(formatHistoryTime(iso(2025, 0, 3, 8, 0), now), '2025年1月3日')
  assert.equal(formatHistoryTime('', now), '')
  assert.equal(formatHistoryTime('not-a-date', now), '')
})
