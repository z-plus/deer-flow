import { readFileSync } from 'node:fs'
import { randomUUID } from 'node:crypto'
import test from 'node:test'
import assert from 'node:assert/strict'
import { computed, ref } from 'vue'
import { conversationTokenUsage } from './token-usage.js'
import { applyTaskEvent, interruptUnfinishedTasks, hasSubtask } from './subtasks.js'
import { createSessionTransport } from './session.js'
import { applyApproval, expireApprovals, hasApproval } from './approvals.js'

// 执行 App 的真实存储/重建逻辑，不复制一份简化实现；DOM 生命周期由测试注入。
const source = readFileSync(new URL('./App.vue', import.meta.url), 'utf8')
  .match(/<script setup>([\s\S]*?)<\/script>/)[1].replace(/^import .*$/gm, '')
const events = [
  { id: 'db-1', event: 'status', data: { status: 'running' } },
  { id: 'db-2', event: 'message', data: { content: '答案', tool_calls: [{ id: 'call', name: 'add', args: { a: 2, b: 3 } }] } },
  { id: 'db-3', event: 'tool', data: { tool_call_id: 'call', name: 'add', content: '5', status: 'success' } },
  { id: 'db-4', event: 'status', data: { status: 'completed', final_content: '答案为 5', token_usage: { input_tokens: 3, output_tokens: 2, total_tokens: 5 } } },
  { id: 'db-5', event: 'end', data: {} },
]
function reply() {
  return { role: 'assistant', content: '', reasoning: '', blocks: [], events: [], status: 'completed', runId: 'r', live: false, storedEvents: structuredClone(events) }
}
function mount({ legacy = null, importFails = false, storageFails = false, authenticated = true, allowDefaultLogin = false } = {}) {
  let boot, removed = false
  const urls = []
  const requests = []
  const fetch = async (url, options) => {
    urls.push(url)
    requests.push({ url, options })
    if (url === '/api/auth/options') return new Response(JSON.stringify({ allow_default_login: allowDefaultLogin, allow_registration: true }))
    if (url === '/api/auth/default-login') return new Response(JSON.stringify({ id: 'local-user', email: 'local-user' }))
    if (url === '/api/auth/me') return new Response(JSON.stringify(authenticated ? { id: 'u', email: 'u@example.com' } : {}), { status: authenticated ? 200 : 401 })
    if (url.endsWith('/import')) return new Response(importFails ? 'unavailable' : '{}', { status: importFails ? 503 : 200 })
    return new Response(JSON.stringify(url === '/api/threads'
      ? [{ id: 't', title: '数据库对话', user: 'local-user' }]
      : { id: 't', title: '数据库对话', messages: [reply()] }))
  }
  const storage = {
    getItem() { if (storageFails) throw new Error('disabled'); return JSON.stringify(legacy) },
    removeItem() { removed = true },
    setItem() { assert.fail('不得再写入浏览器存储') },
  }
  const app = new Function('computed', 'ref', 'nextTick', 'onMounted', 'onBeforeUnmount', 'conversationTokenUsage', 'applyTaskEvent', 'interruptUnfinishedTasks', 'hasSubtask', 'createSessionTransport', 'applyApproval', 'expireApprovals', 'hasApproval', 'crypto', 'fetch', 'localStorage', source + '\nreturn {hydrate, consume, conversations, notice, importLegacy, legacyConfirmed, sessionUser, clearSession, authenticate, authOptions}')(
    computed, ref, () => {}, fn => { boot = fn }, () => {}, conversationTokenUsage, applyTaskEvent, interruptUnfinishedTasks, hasSubtask, createSessionTransport, applyApproval, expireApprovals, hasApproval, { randomUUID }, fetch, storage,
  )
  return { app, boot: () => boot(), urls, requests, removed: () => removed }
}

test('子任务事件刷新恢复、重复帧去重，卡片用量不重复加入主回答', () => {
  const { app } = mount()
  const base = { run_id: 'r', task_id: 'call', execution_id: 'child', description: '计算', subagent_type: 'general-purpose' }
  const custom = (n, data) => ({ id: `db-${n}`, event: 'custom', data: { ...base, ...data } })
  const message = reply()
  message.storedEvents = [
    custom(1, { type: 'task_started', sequence: 1 }),
    custom(2, { type: 'task_running', sequence: 2, message_index: 1, message: { type: 'ai', content: '结果' }, usage: { input_tokens: 3, output_tokens: 2, total_tokens: 5 } }),
    custom(3, { type: 'task_completed', sequence: 3, result: '完成', usage: { input_tokens: 3, output_tokens: 2, total_tokens: 5 } }),
    { id: 'db-4', event: 'status', data: { status: 'completed', token_usage: { input_tokens: 6, output_tokens: 4, total_tokens: 10 } } },
  ]
  const duplicate = structuredClone(message.storedEvents[1])
  const restored = app.hydrate({ messages: [message] }).messages[0]
  const task = restored.subtasks[0]
  assert.equal(task.status, 'completed')
  assert.equal(task.result, '完成')
  assert.equal(restored.blocks.filter(b => b.type === 'subagent').length, 1)
  assert.equal(hasSubtask(restored, { name: 'task', id: 'call' }), true)
  app.consume(`id: ${duplicate.id}\nevent: custom\ndata: ${JSON.stringify(duplicate.data)}`, restored)
  assert.equal(task.steps.length, 1)
  assert.equal(conversationTokenUsage([restored]).total_tokens, 10)
})

test('审批重放去重、终态不倒退，服务已结束的待审批卡片失效', () => {
  const { app } = mount()
  const data = { approval_id: 'approval-1', run_id: 'r', tool_call_id: 'write-1', tool_name: 'write_file', args: { path: '/mnt/user-data/workspace/a.txt', content: 'new' }, fingerprint: 'a'.repeat(64), status: 'pending' }
  const target = { ...reply(), live: true, storedEvents: undefined, status: 'running' }
  const frame = (n, payload) => `id: db-${n}\nevent: approval\ndata: ${JSON.stringify(payload)}`
  app.consume(frame(1, data), target)
  app.consume(frame(1, data), target)
  assert.equal(target.approvals.length, 1)
  assert.equal(target.blocks.filter(b => b.type === 'approval').length, 1)
  assert.equal(hasApproval(target, { id: 'write-1' }), true)
  app.consume(frame(2, { ...data, status: 'approved' }), target)
  applyApproval(target, data) // 旧 pending 不能覆盖已批准。
  assert.equal(target.approvals[0].status, 'approved')
  const historical = { ...reply(), status: 'waiting_approval', live: false, interrupted: true, storedEvents: [{ id: 'db-1', event: 'approval', data }] }
  app.hydrate({ messages: [historical] })
  assert.equal(historical.approvals[0].status, 'expired')
  assert.equal(historical.status, 'failed')
  assert.equal(applyApproval(target, { ...data, run_id: 'other' }), null)
})

test('累计快照替换、并行任务隔离，迟到步骤不覆盖终态', () => {
  const reply = { runId: 'r' }
  const base = { task_id: 'call', execution_id: 'one' }
  const usage = n => ({ input_tokens: n, output_tokens: 0, total_tokens: n })
  const task = applyTaskEvent(reply, { ...base, type: 'task_running', sequence: 2, message_index: 1, message: { type: 'ai' }, usage: usage(100) })
  applyTaskEvent(reply, { ...base, type: 'task_completed', sequence: 4, usage: usage(200), result: 'done' })
  applyTaskEvent(reply, { ...base, type: 'task_running', sequence: 3, message_index: 2, message: { type: 'tool', content: 'late' }, usage: usage(150) })
  applyTaskEvent(reply, { ...base, type: 'task_running', sequence: 3, message_index: 2, message: { type: 'tool' } })
  assert.equal(task.status, 'completed')
  assert.equal(task.usage.total_tokens, 200)
  assert.equal(task.steps.length, 2)
  applyTaskEvent(reply, { ...base, execution_id: 'two', type: 'task_started', sequence: 1 })
  interruptUnfinishedTasks(reply)
  assert.equal(reply.subtasks[1].status, 'interrupted')
  applyTaskEvent(reply, { ...base, execution_id: 'two', type: 'task_cancelled', sequence: 2 })
  assert.equal(reply.subtasks[1].status, 'cancelled')
  assert.equal(applyTaskEvent(reply, { ...base, run_id: 'other', type: 'task_started' }), null)
  assert.equal(applyTaskEvent(reply, { ...base, type: 'unknown' }), null)
  assert.equal(reply.subtasks.length, 2)
})

test('数据库事件重建正文、工具、用量，重复帧不再拼接内容', () => {
  const { app } = mount()
  const restored = app.hydrate({ messages: [reply()] }).messages[0]
  assert.equal(restored.content, '答案')
  assert.equal(restored.finalContent, '答案为 5')
  assert.equal(restored.tokenUsage.total_tokens, 5)
  assert.equal(restored.blocks.find(b => b.type === 'tool').tool.output, '5')
  app.consume('id: db-2\nevent: message\ndata: {"content":"答案"}', restored)
  assert.equal(restored.content, '答案')
  assert.equal(restored.status, 'completed')
})

test('迁移确认后才删除旧记录，并从 API 加载会话', async () => {
  const state = mount({ legacy: { conversations: [{ id: 'old', messages: [] }] } })
  await state.boot()
  assert.equal(state.removed(), false)
  assert.equal(state.urls.some(url => url.endsWith('/import')), false)
  state.app.legacyConfirmed.value = true
  await state.app.importLegacy()
  assert.equal(state.removed(), true)
  assert.equal(state.app.conversations.value[0].title, '数据库对话')
  assert.equal(state.app.conversations.value[0].messages[0].finalContent, '答案为 5')
})

test('迁移失败保留旧记录，同时仍可读取数据库', async () => {
  const state = mount({ legacy: { conversations: [{ id: 'old', messages: [] }] }, importFails: true })
  await state.boot()
  state.app.legacyConfirmed.value = true
  await state.app.importLegacy()
  assert.equal(state.removed(), false)
  assert.match(state.app.notice.value, /迁移失败/)
  assert.equal(state.app.conversations.value.length, 1)
})

test('浏览器存储不可用时不影响数据库对话', async () => {
  const state = mount({ storageFails: true })
  await state.boot()
  assert.equal(state.app.conversations.value[0].id, 't')
})

test('未登录不加载私有对话，退出清理已加载账号数据', async () => {
  const anonymous = mount({ authenticated: false })
  await anonymous.boot()
  assert.deepEqual(anonymous.urls, ['/api/auth/options', '/api/auth/me'])
  assert.equal(anonymous.app.conversations.value.length, 0)
  const signedIn = mount()
  await signedIn.boot()
  assert.equal(signedIn.app.sessionUser.value.id, 'u')
  signedIn.app.clearSession()
  assert.equal(signedIn.app.sessionUser.value, null)
  assert.equal(signedIn.app.conversations.value.length, 0)
})

test('默认账号使用服务端开关，不提交邮箱密码或可选身份', async () => {
  const state = mount({ authenticated: false, allowDefaultLogin: true })
  await state.boot()
  assert.equal(state.app.authOptions.value.allow_default_login, true)
  await state.app.authenticate({ action: 'default-login' })
  const request = state.requests.find(r => r.url === '/api/auth/default-login')
  assert.deepEqual(JSON.parse(request.options.body), {})
  assert.equal(state.app.sessionUser.value.id, 'local-user')
})

test('没有活跃生产者的旧回答保留部分内容并显示中断', () => {
  const { app } = mount()
  const old = reply()
  old.status = 'running'
  old.interrupted = true
  old.storedEvents = events.slice(0, 2)
  const result = app.hydrate({ messages: [old] }).messages[0]
  assert.equal(result.content, '答案')
  assert.equal(result.status, 'failed')
  assert.match(result.error, /中断/)
})

test('完成事件不被旧 running 快照或 interrupted 标记覆盖', () => {
  const { app } = mount()
  const old = reply()
  old.status = 'running'
  old.interrupted = true
  const result = app.hydrate({ messages: [old] }).messages[0]
  assert.equal(result.status, 'completed')
  assert.equal(result.finalContent, '答案为 5')
  assert.equal(result.tokenUsage.total_tokens, 5)
  assert.equal(result.error || '', '')
})
