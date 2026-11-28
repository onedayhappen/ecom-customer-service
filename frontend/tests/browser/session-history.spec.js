import { test, expect } from '@playwright/test'

const sessions = [
  {
    session_id: 'history-1',
    title: '优惠券怎么用？',
    created_at: '2026-10-20T10:00:00',
    last_activity: '2026-10-20T10:05:00',
    message_count: 2,
    mode: 'bot',
  },
  {
    session_id: 'history-2',
    title: '我的订单到哪了。',
    created_at: '2026-09-01T09:00:00',
    last_activity: '2026-09-01T09:02:00',
    message_count: 2,
    mode: 'bot',
  },
]

function message(sequence, role, content, at) {
  return {
    sequence,
    kind: 'message',
    actor: role === 'user' ? 'alice' : 'bot',
    visibility: 'public',
    created_at: at,
    payload: { role, content },
  }
}

const transcripts = {
  'history-1': [
    message(1, 'user', '优惠券怎么用？', '2026-10-20T10:00:00'),
    message(2, 'assistant', '满减券在结算页自动抵扣。', '2026-10-20T10:05:00'),
  ],
  'history-2': [
    message(1, 'user', '我的订单到哪了。', '2026-09-01T09:00:00'),
    message(2, 'assistant', '订单已发货，正在运输中。', '2026-09-01T09:02:00'),
  ],
}

async function prepare(page) {
  await page.addInitScript(() => {
    window.EventSource = class {
      addEventListener() {}
      close() {}
    }
  })
  await page.route(/\/api\/(?:v1|commerce)\//, async (route) => {
    const path = new URL(route.request().url()).pathname
    if (path.endsWith('/support/me'))
      return route.fulfill({ json: { user_id: 'alice', role: 'customer' } })
    if (path === '/api/v1/sessions') return route.fulfill({ json: { sessions, next_offset: null } })
    if (path.endsWith('/transcript')) {
      const sid = path.split('/')[4]
      const events = transcripts[sid] || []
      return route.fulfill({
        json: { events, cursor: events.length, state: { mode: 'bot' }, next_before: null },
      })
    }
    return route.fulfill({ json: {} })
  })
  await page.goto('/')
  await expect(page.getByRole('textbox', { name: '咨询内容' })).toBeVisible()
}

test('历史对话可展开、切换会话并在右侧显示只读内容', async ({ page }) => {
  await prepare(page)
  const toggle = page.getByRole('button', { name: /历史对话/ })
  await expect(toggle).toHaveAttribute('aria-expanded', 'false')
  await toggle.click()
  await expect(toggle).toHaveAttribute('aria-expanded', 'true')
  await expect(page.getByText('共 2 次咨询')).toBeVisible()
  await expect(page.getByRole('button', { name: /优惠券怎么用/ })).toBeVisible()
  await page.screenshot({ path: test.info().outputPath('history-list.png') })

  await page.getByRole('button', { name: /优惠券怎么用/ }).click()
  await expect(page.getByRole('heading', { name: '优惠券怎么用？' })).toBeVisible()
  await expect(page.getByText('满减券在结算页自动抵扣。')).toBeVisible()
  await expect(page.getByText('这是历史会话记录，如需继续咨询请返回当前对话。')).toBeVisible()
  await expect(page.getByRole('textbox', { name: '咨询内容' })).toBeHidden()
  await page.screenshot({ path: test.info().outputPath('history-conversation.png') })

  await page.getByRole('button', { name: /我的订单到哪了/ }).click()
  await expect(page.getByRole('heading', { name: '我的订单到哪了。' })).toBeVisible()
  await expect(page.getByText('订单已发货，正在运输中。')).toBeVisible()
  await expect(page.getByText('满减券在结算页自动抵扣。')).toHaveCount(0)

  await page.getByRole('button', { name: '返回当前咨询' }).click()
  await expect(page.getByRole('textbox', { name: '咨询内容' })).toBeVisible()
})

test('窄屏下历史对话仍可展开并查看内容', async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 640 })
  await prepare(page)
  await page.getByRole('button', { name: /历史对话/ }).click()
  const first = page.getByRole('button', { name: /优惠券怎么用/ })
  await expect(first).toBeVisible()
  await first.click()
  await expect(page.getByRole('heading', { name: '优惠券怎么用？' })).toBeVisible()
  await expect(page.getByRole('button', { name: '返回当前咨询' })).toBeVisible()
  await expect(page.getByRole('textbox', { name: '咨询内容' })).toBeHidden()
})
