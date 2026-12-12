import { readFileSync } from 'node:fs'
import { randomUUID } from 'node:crypto'
import test from 'node:test'
import assert from 'node:assert/strict'
import { computed, ref } from 'vue'
import { conversationTokenUsage } from './token-usage.js'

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
function mount({ legacy = null, importFails = false, storageFails = false } = {}) {
  let boot, removed = false
  const urls = []
  const fetch = async (url) => {
    urls.push(url)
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
  const app = new Function('computed', 'ref', 'nextTick', 'onMounted', 'onBeforeUnmount', 'conversationTokenUsage', 'crypto', 'fetch', 'localStorage', source + '\nreturn {hydrate, consume, conversations, notice}')(
    computed, ref, () => {}, fn => { boot = fn }, () => {}, conversationTokenUsage, { randomUUID }, fetch, storage,
  )
  return { app, boot: () => boot(), urls, removed: () => removed }
}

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
  assert.equal(state.removed(), true)
  assert.equal(state.app.conversations.value[0].title, '数据库对话')
  assert.equal(state.app.conversations.value[0].messages[0].finalContent, '答案为 5')
})

test('迁移失败保留旧记录，同时仍可读取数据库', async () => {
  const state = mount({ legacy: { conversations: [{ id: 'old', messages: [] }] }, importFails: true })
  await state.boot()
  assert.equal(state.removed(), false)
  assert.match(state.app.notice.value, /迁移失败/)
  assert.equal(state.app.conversations.value.length, 1)
})

test('浏览器存储不可用时不影响数据库对话', async () => {
  const state = mount({ storageFails: true })
  await state.boot()
  assert.equal(state.app.conversations.value[0].id, 't')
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
