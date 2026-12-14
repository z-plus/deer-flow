<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import { conversationTokenUsage } from './token-usage'
import { applyTaskEvent, interruptUnfinishedTasks, hasSubtask } from './subtasks'
import SubagentCard from './SubagentCard.vue'
import LoginForm from './LoginForm.vue'
import { createSessionTransport } from './session'
import ApprovalCard from './ApprovalCard.vue'
import { applyApproval, expireApprovals, hasApproval } from './approvals'

// 旧匿名浏览器记录只能在登录后明确确认归属再导入，不自动分配给首个账号。
const LEGACY_KEY = 'mini-deerflow-conversations-v1'
const loading = ref(false)
const conversations = ref([])
const selected = ref('')
const draft = ref('')
const connected = ref(false)
const sending = ref(false)
const cancellingRun = ref('')
const notice = ref('')
const panel = ref(false)
const scrollArea = ref(null)
const sessionUser = ref(null)
const authBusy = ref(true)
const authNotice = ref('')
const authOptions = ref({ allow_registration: false, allow_default_login: false })
const oldPassword = ref(''), newPassword = ref('')
const legacyConfirmed = ref(false)
const approvalMode = ref('request')
const current = computed(() => conversations.value.find(c => c.id === selected.value))
const conversationUsage = computed(() => conversationTokenUsage(current.value?.messages))
const active = computed(() => current.value?.messages.findLast(m => m.role === 'assistant'))
const pending = computed(() => active.value && !['completed', 'failed', 'cancelled'].includes(active.value.status))
let controller, retryTimer, generation = 0
const apiFetch = createSessionTransport(fetch, () => typeof document === 'undefined' ? '' : document.cookie, () => clearSession('会话已失效，请重新登录。'))

function clearSession(message = '') {
  // 先停止订阅并改变 generation，旧账号的在途请求不能再更新新账号页面。
  stop()
  sessionUser.value = null
  conversations.value = []
  selected.value = ''; draft.value = ''; panel.value = false
  oldPassword.value = ''; newPassword.value = ''; legacyConfirmed.value = false
  approvalMode.value = 'request'
  authNotice.value = message
}

async function loadConversations() {
  const token = generation
  loading.value = true
  try {
    const rows = await (await checked(await apiFetch('/api/threads'))).json()
    if (token !== generation) return
    conversations.value = rows
    loading.value = false
    if (rows.length) await selectChat(rows[0].id)
    else await newChat()
  } catch (exc) { if (sessionUser.value) notice.value = `读取数据库对话失败：${exc.message}` }
  finally { loading.value = false }
}

async function authenticate({ action, email, password }) {
  if (authBusy.value) return
  authBusy.value = true; authNotice.value = ''; notice.value = ''
  try {
    const response = await checked(await apiFetch(`/api/auth/${action}`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(action === 'default-login' ? {} : { email, password }) }))
    sessionUser.value = await response.json()
    await loadConversations()
  } catch (exc) { authNotice.value = exc.message }
  finally { authBusy.value = false }
}

async function logout() {
  if (authBusy.value) return
  authBusy.value = true
  try {
    await checked(await apiFetch('/api/auth/logout', { method: 'POST' }))
    clearSession()
  } catch (exc) { notice.value = `退出失败：${exc.message}` }
  finally { authBusy.value = false }
}

async function changePassword() {
  if (authBusy.value) return
  authBusy.value = true
  try {
    await checked(await apiFetch('/api/auth/change-password', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ current_password: oldPassword.value, new_password: newPassword.value }) }))
    oldPassword.value = ''; newPassword.value = ''
    notice.value = '密码已修改，其他旧登录会话已失效。'
  } catch (exc) { notice.value = exc.message }
  finally { authBusy.value = false }
}

async function importLegacy() {
  if (!sessionUser.value || !legacyConfirmed.value) return
  try {
    const legacy = JSON.parse(localStorage.getItem(LEGACY_KEY) || 'null')
    if (!Array.isArray(legacy?.conversations) || !legacy.conversations.length) { notice.value = '没有本机旧记录。'; return }
    await checked(await apiFetch('/api/threads/import', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ conversations: legacy.conversations }) }))
    // 只有服务器确认成功才删旧副本；失败/无权限时保留本机数据。
    localStorage.removeItem(LEGACY_KEY)
    legacyConfirmed.value = false
    await loadConversations()
  } catch (exc) { notice.value = `旧记录迁移失败，已保留原数据：${exc.message}` }
}

onMounted(async () => {
  try {
    authOptions.value = await (await checked(await apiFetch('/api/auth/options'))).json()
    const response = await apiFetch('/api/auth/me')
    if (response.status === 401) return
    sessionUser.value = await (await checked(response)).json()
    await loadConversations()
  } catch (exc) { authNotice.value = `恢复登录失败：${exc.message}` }
  finally { authBusy.value = false }
})

function stop() {
  generation++
  clearTimeout(retryTimer)
  controller?.abort()
  connected.value = false
}
async function newChat() {
  if (sending.value || loading.value) return
  stop()
  loading.value = true
  notice.value = ''
  try {
    const chat = await (await checked(await apiFetch('/api/threads', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({}),
    }))).json()
    chat.messages = []
    conversations.value.unshift(chat)
    selected.value = chat.id
  } catch (exc) { notice.value = `创建对话失败：${exc.message}` }
  finally { loading.value = false }
}
function hydrate(chat) {
  chat.messages ||= []
  for (const reply of chat.messages) {
    if (reply.role !== 'assistant') continue
    const status = reply.status, error = reply.error
    const terminalEvent = (reply.storedEvents || []).some(event => event.event === 'status' && ['completed', 'failed', 'cancelled'].includes(event.data?.status))
    for (const event of reply.storedEvents || []) {
      consume(`id: ${event.id}\nevent: ${event.event}\ndata: ${JSON.stringify(event.data)}`, reply, true)
    }
    delete reply.storedEvents
    if (!reply.live && !terminalEvent) { reply.status = status; reply.error = error || reply.error }
    if (reply.interrupted && !terminalEvent) {
      reply.status = 'failed'
      reply.error = '服务已重启，之前的执行已中断；历史内容已从数据库恢复。'
    }
    if (!reply.live && ['completed', 'failed', 'cancelled'].includes(reply.status)) interruptUnfinishedTasks(reply)
    if (!reply.live) expireApprovals(reply)
  }
  return chat
}
async function selectChat(id) {
  stop()
  const token = generation
  selected.value = id
  notice.value = ''
  loading.value = true
  try {
    const chat = hydrate(await (await checked(await apiFetch(`/api/threads/${encodeURIComponent(id)}`))).json())
    if (token !== generation) return
    const index = conversations.value.findIndex(c => c.id === id)
    if (index >= 0) conversations.value[index] = chat
    if (pending.value && active.value?.approvalMode) approvalMode.value = active.value.approvalMode
  } catch (exc) { if (token === generation) notice.value = `读取对话失败：${exc.message}` }
  finally { if (token === generation) loading.value = false }
  if (token === generation && active.value?.live && !active.value.ended) {
    void subscribe(active.value)
  }
  scrollBottom()
}
function scrollBottom() {
  nextTick(() => { if (scrollArea.value) scrollArea.value.scrollTop = scrollArea.value.scrollHeight })
}
function text(value) {
  if (typeof value === 'string') return value
  if (Array.isArray(value)) return value.map(b => typeof b === 'string' ? b : b.text || '').join('')
  return value ? JSON.stringify(value) : ''
}
function appendTextBlock(reply, type, value) {
  const content = text(value)
  if (!content) return
  reply.blocks ||= []
  const last = reply.blocks.at(-1)
  // 连续到达的同类 token 合并；一旦中间出现工具块，后续正文会创建新块。
  if (last?.type === type) last.content += content
  else reply.blocks.push({ key: crypto.randomUUID(), type, content })
}
function toolBlocks(reply) {
  reply.blocks ||= []
  return reply.blocks.filter(block => block.type === 'tool')
}
function rememberToolCalls(reply, calls, chunked = false) {
  if (!Array.isArray(calls)) return
  for (const [index, call] of calls.entries()) {
    const chunkIndex = call.index ?? index
    const blocks = toolBlocks(reply)
    // id 唯一标识一次调用。无 id 的后续参数分片只更新最近尚未完成的调用。
    let block = call.id
      ? blocks.find(item => item.tool.id === call.id)
      : [...blocks].reverse().find(
          item => item.tool.status === 'calling' && item.tool.chunkIndex === chunkIndex,
        )
    if (!block) {
      block = {
        key: call.id || crypto.randomUUID(),
        type: 'tool',
        tool: { id: call.id || '', chunkIndex, name: call.name || '工具', args: '', status: 'calling', output: '' },
      }
      // 卡片在首次看到 tool call 的位置插入，之后只原地更新这张卡片。
      reply.blocks.push(block)
    }
    const tool = block.tool
    if (call.name) tool.name = call.name
    if (call.id) tool.id = call.id
    if (call.args !== undefined) {
      const args = typeof call.args === 'string' ? call.args : JSON.stringify(call.args, null, 2)
      tool.args = chunked ? `${tool.args}${args}` : args
    }
  }
}
function rememberToolResult(reply, data) {
  let block = toolBlocks(reply).find(item => item.tool.id && item.tool.id === data.tool_call_id)
  if (!block) {
    block = {
      key: data.tool_call_id || crypto.randomUUID(),
      type: 'tool',
      tool: { id: data.tool_call_id || '', name: data.name || '工具', args: '', status: 'running', output: '' },
    }
    reply.blocks.push(block)
  }
  const tool = block.tool
  tool.name = data.name || tool.name
  tool.status = data.status || 'success'
  tool.output = text(data.content)
  tool.artifact = data.artifact
}
// 示例：同一子任务连续收到多个 running，只更新同一个卡片对象。
// 卡片绑定该对象，步骤与用量更新后 Vue 自动刷新；数据库重放也走此入口。
function rememberTask(reply, data) {
  const task = applyTaskEvent(reply, data)
  if (!task) return
  reply.blocks ||= []
  if (!reply.blocks.some(block => block.type === 'subagent' && block.task.key === task.key)) {
    reply.blocks.push({ key: task.key, type: 'subagent', task })
  }
}

function approvalTool(reply, approval) {
  return toolBlocks(reply).find(block => block.tool.id === approval.tool_call_id)?.tool
}

async function refreshApprovals(reply) {
  const cursor = reply.cursor
  try {
    const snapshot = await (await checked(await apiFetch(`/api/runs/${encodeURIComponent(reply.runId)}/approvals`))).json()
    // 查询期间若 SSE 已推进，不能用旧快照覆盖较新的决定；事件流会继续更新。
    if (reply.cursor !== cursor) return
    if (!snapshot.live) { expireApprovals(reply); return }
    for (const a of snapshot.approvals) applyApproval(reply, a, true)
  } catch (exc) { notice.value = `查询审批失败：${exc.message}` }
}

async function decideApproval(reply, approval, decision) {
  if (approval.busy || approval.status !== 'pending') return
  approval.busy = true
  try {
    const result = await (await checked(await apiFetch(`/api/runs/${encodeURIComponent(reply.runId)}/approvals/${encodeURIComponent(approval.approval_id)}`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ decision, fingerprint: approval.fingerprint }) }))).json()
    applyApproval(reply, result)
  } catch (exc) {
    notice.value = `审批提交失败：${exc.message}`
    await refreshApprovals(reply)
  } finally { approval.busy = false }
}
async function checked(response) {
  if (!response.ok) throw new Error(`HTTP ${response.status}: ${await response.text()}`)
  return response
}
// 数据库保存消息事件与序号；刷新时先重建展示，再从最新游标继续订阅。
function consume(frame, reply, replay = false) {
  let id = '', event = 'message'
  const lines = []
  for (const line of frame.split('\n')) {
    const colon = line.indexOf(':')
    const key = colon < 0 ? line : line.slice(0, colon)
    const value = colon < 0 ? '' : line.slice(colon + 1).replace(/^ /, '')
    if (key === 'id') id = value
    if (key === 'event') event = value
    if (key === 'data') lines.push(value)
  }
  let data
  try { data = JSON.parse(lines.join('\n')) } catch { data = lines.join('\n') }
  // 原始帧先记录，再做业务去重；心跳、未知事件和重放帧也保留供排查。
  reply.events ||= []
  reply.events.unshift({ id, event: !lines.length && frame.startsWith(':') ? 'heartbeat' : event, data, raw: frame })
  if (!lines.length) { return false }
  if (id && reply.cursor) {
    const seq = value => Number(value.split('-').at(-1))
    if (seq(id) <= seq(reply.cursor)) { return false }
  }
  if (event === 'message') {
    reply.content += text(data.content)
    reply.reasoning += text(data.reasoning_content)
    // 按当前 SSE 事件中的字段顺序写入展示流；跨事件严格保持到达顺序。
    appendTextBlock(reply, 'content', data.content)
    appendTextBlock(reply, 'reasoning', data.reasoning_content)
    rememberToolCalls(reply, data.tool_call_chunks, true)
    rememberToolCalls(reply, data.tool_calls)
  }
  if (event === 'tool') rememberToolResult(reply, data)
  if (event === 'custom') rememberTask(reply, data)
  if (event === 'approval') applyApproval(reply, data)
  if (event === 'status') {
    reply.status = data.status
    if (data.approval_mode) reply.approvalMode = data.approval_mode
    reply.error = data.error || ''
    if ('token_usage' in data) reply.tokenUsage = data.token_usage
    if ('stop_reason' in data) reply.stopReason = data.stop_reason
    if ('model_error' in data) reply.modelError = data.model_error
    if (data.status === 'completed' && data.final_content != null) {
      // messages 流可能早于保护器修改 State；单独展示最终回答，保留过程块供调试。
      reply.finalContent = text(data.final_content)
      for (const block of toolBlocks(reply)) {
        if (block.tool.status === 'calling') block.tool.status = reply.stopReason ? 'blocked' : 'not_executed'
      }
    }
  }
  if (event === 'gap') {
    reply.gap = true
    reply.error = '部分历史事件已被服务端裁剪，回答可能不完整。'
  }
  if (event === 'status' && ['completed', 'failed', 'cancelled'].includes(reply.status)) interruptUnfinishedTasks(reply)
  if (event === 'status' && ['completed', 'failed', 'cancelled'].includes(reply.status)) expireApprovals(reply)
  if (id) reply.cursor = id
  if (event === 'end') {
    reply.ended = true
    expireApprovals(reply)
    interruptUnfinishedTasks(reply)
    if (!['completed', 'failed', 'cancelled'].includes(reply.status)) {
      reply.status = 'failed'
      reply.error = '执行已中断，历史事件已读取完毕。'
    }
  }

  if (!replay) scrollBottom()
  return event === 'end' || event === 'gap'
}
async function subscribe(reply) {
  stop()
  void refreshApprovals(reply)
  const token = generation
  controller = new AbortController()
  const signal = controller.signal
  connected.value = true
  let reader, finished = false
  try {
    const headers = { Accept: 'text/event-stream' }
    if (reply.cursor) headers['Last-Event-ID'] = reply.cursor
    const response = await checked(await apiFetch(`/api/runs/${encodeURIComponent(reply.runId)}/stream`, { method: 'POST', headers, signal }))
    reader = response.body.getReader()
    const decoder = new TextDecoder()
    let buffer = ''
    while (!finished) {
      const { value, done } = await reader.read()
      buffer += decoder.decode(value, { stream: !done })
      let match
      while ((match = /\r?\n\r?\n/.exec(buffer))) {
        finished = consume(buffer.slice(0, match.index).replace(/\r\n/g, '\n'), reply)
        buffer = buffer.slice(match.index + match[0].length)
        if (finished) break
      }
      if (done) {
        // 连接关闭时仍保存没有以空行结尾的残余帧，便于定位异常断流。
        if (!finished && buffer.trim()) consume(buffer.replace(/\r\n/g, '\n'), reply)
        break
      }
    }
  } catch (exc) {
    if (exc.name !== 'AbortError' && token === generation) {
      notice.value = `连接中断：${exc.message}`
      if (exc.message.startsWith('HTTP 404')) {
        reply.status = 'failed'
        reply.error = '服务端找不到此 Run，可能已经重启。已保存的聊天记录仍可查看。'

      }
    }
  } finally {
    if (reader) { await reader.cancel().catch(() => {}); reader.releaseLock() }
    if (token === generation) {
      connected.value = false
      // 网络断开后自动续传；主动切换会话或断开会改变 generation，阻止旧任务重连。
      if (!finished && !signal.aborted && !['completed', 'failed', 'cancelled'].includes(reply.status)) {
        retryTimer = setTimeout(() => { notice.value = ''; void subscribe(reply) }, 2000)
      }
    }
  }
}
async function send() {
  if (!draft.value.trim() || sending.value || pending.value || loading.value || !current.value) return
  const chat = current.value
  const content = draft.value.trim()
  const mode = approvalMode.value
  const userMessage = { id: crypto.randomUUID(), role: 'user', content }
  const reply = { id: crypto.randomUUID(), role: 'assistant', content: '', reasoning: '', blocks: [], status: 'creating', cursor: '', runId: '', events: [], error: '', approvalMode: mode }
  chat.messages.push(userMessage, reply)
  // 使用响应式对象接收流，确保 Vue 在每个增量到达后更新页面。
  const target = chat.messages.at(-1)
  if (chat.title === '新对话') chat.title = content.slice(0, 28)
  draft.value = ''
  sending.value = true
  notice.value = ''

  scrollBottom()
  try {
    const response = await checked(await apiFetch(`/api/threads/${encodeURIComponent(chat.id)}/runs`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ message: content, approval_mode: mode }),
    }))
    const snapshot = await response.json()
    target.runId = snapshot.run_id
    target.status = snapshot.status
    target.snapshot = snapshot

    if (selected.value === chat.id) void subscribe(target)
  } catch (exc) { target.status = 'failed'; target.error = exc.message;  }
  finally { sending.value = false }
}
async function query() {
  if (!active.value?.runId) return
  try {
    const reply = active.value
    reply.snapshot = await (await checked(await apiFetch(`/api/runs/${encodeURIComponent(reply.runId)}`))).json()

  } catch (exc) { notice.value = exc.message }
}

async function cancelRun() {
  // 固定本次操作对应的消息，切换会话后也只更新原来的 Run。
  const reply = active.value
  if (!reply?.runId || !pending.value || cancellingRun.value) return
  cancellingRun.value = reply.runId
  notice.value = ''
  try {
    const snapshot = await (await checked(await apiFetch(
      `/api/runs/${encodeURIComponent(reply.runId)}`, { method: 'DELETE' },
    ))).json()
    // 采用服务端实际状态，处理取消时任务已经完成的竞态。
    reply.snapshot = snapshot
    reply.status = snapshot.status
    reply.error = snapshot.error || ''

    // 保留 SSE 订阅，让剩余消息和 end 正常到达；断线时终态会阻止自动重连。
  } catch (exc) {
    notice.value = `停止生成失败：${exc.message}`
  } finally {
    cancellingRun.value = ''
  }
}
onBeforeUnmount(stop)
</script>

<template>
  <LoginForm v-if="!sessionUser" :busy="authBusy" :error="authNotice" :allow-default-login="authOptions.allow_default_login" :allow-registration="authOptions.allow_registration" @authenticate="authenticate" />
  <div v-else class="chat-shell">
    <aside class="sidebar">
      <div class="brand">◈ Mini DeerFlow</div>
      <div class="account"><span :title="sessionUser.email">{{ sessionUser.email }}</span><button @click="logout">退出</button></div>
      <details class="account-settings"><summary>账号设置</summary><form v-if="sessionUser.id !== 'local-user'" @submit.prevent="changePassword"><input v-model="oldPassword" type="password" autocomplete="current-password" placeholder="当前密码" required><input v-model="newPassword" type="password" autocomplete="new-password" placeholder="新密码（至少6字符）" required minlength="6" maxlength="1024"><button>修改密码</button></form><label><input v-model="legacyConfirmed" type="checkbox">确认本机旧记录属于当前账号</label><button :disabled="!legacyConfirmed" @click="importLegacy">导入本机旧记录</button></details>
      <button class="primary" @click="newChat" :disabled="sending || loading">＋ 新对话</button>
      <div class="conversation-heading">对话记录 <span>{{ conversations.length }}</span></div>
      <nav class="conversation-list" aria-label="对话记录">
        <button v-for="chat in conversations" :key="chat.id" class="conversation" :class="{ selected: selected === chat.id }" :aria-current="selected === chat.id ? 'page' : undefined" :title="chat.title" @click="selectChat(chat.id)" :disabled="sending || loading">
          <svg class="conversation-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true"><path d="M20 11.5a8 8 0 0 1-8 8H5l-3 2v-10a9 9 0 0 1 18 0Z" /></svg>
          <span class="conversation-title">{{ chat.title }}</span>
        </button>
      </nav>
      <p class="hint">对话与消息保存在数据库<br>刷新后从服务端恢复</p>
    </aside>
    <main class="chat-main">
      <header><div><strong>{{ current?.title || '新对话' }}</strong><p>Mini DeerFlow · 持续对话</p></div><div class="actions"><span class="badge" :class="{ live: connected }">{{ connected ? '● 正在接收' : pending ? '等待重新连接' : '就绪' }}</span><button @click="panel = !panel">{{ panel ? '收起详情' : '调试详情' }}</button></div></header>
      <div class="conversation-usage" aria-live="polite">
        <strong>当前对话累计 {{ conversationUsage.total_tokens.toLocaleString() }} Token</strong>
        <span>输入 {{ conversationUsage.input_tokens.toLocaleString() }} · 输出 {{ conversationUsage.output_tokens.toLocaleString() }}</span>
        <small>{{ conversationUsage.missing ? `有 ${conversationUsage.missing} 次回答尚无用量报告，当前为已报告合计` : '按已报告的 Run 用量累计' }}{{ pending ? ' · 本次回答结束后更新' : '' }}</small>
      </div>
      <div v-if="notice" class="notice" role="alert">{{ notice }}</div>
      <section ref="scrollArea" class="messages" aria-live="polite">
        <div v-if="!current?.messages.length" class="welcome"><span>◈</span><h1>我们从哪里开始？</h1><p>发送一条消息，开始你的 Agent 对话。</p></div>
        <article v-for="item in current?.messages" :key="item.id" class="message" :class="item.role">
          <div class="avatar">{{ item.role === 'user' ? '你' : '◈' }}</div>
          <div class="message-body">
            <div class="role-label">{{ item.role === 'user' ? '你' : 'Mini DeerFlow' }}<span v-if="item.role === 'assistant'">{{ item.status === 'waiting_approval' ? '等待工具审批' : item.status }}</span></div>
            <template v-if="item.role === 'assistant' && item.blocks?.length">
              <template v-for="block in item.blocks" :key="block.key">
                <div v-if="block.type === 'content'" class="content output-block">{{ block.content }}</div>
                <details v-else-if="block.type === 'reasoning'" class="reasoning output-block"><summary>模型返回的推理内容</summary><div class="content">{{ block.content }}</div></details>
                <ApprovalCard v-else-if="block.type === 'approval'" :approval="block.approval" :tool="approvalTool(item, block.approval)" :live="!['completed','failed','cancelled'].includes(item.status) && !item.interrupted" @decide="decision => decideApproval(item, block.approval, decision)" />
                <SubagentCard v-else-if="block.type === 'subagent'" :task="block.task" />
                <div v-else-if="block.type === 'tool' && !hasSubtask(item, block.tool) && !hasApproval(item, block.tool)" class="tools output-block"><details class="tool-card" open><summary><span>⚙ {{ block.tool.name }}</span><em :class="block.tool.status">{{ block.tool.status === 'calling' ? '调用中' : block.tool.status }}</em></summary><div v-if="block.tool.args" class="tool-block"><label>输入参数</label><pre>{{ block.tool.args }}</pre></div><div v-if="block.tool.output" class="tool-block"><label>工具输出</label><pre>{{ block.tool.output }}</pre></div><div v-if="block.tool.artifact" class="tool-block"><label>Artifact</label><pre>{{ JSON.stringify(block.tool.artifact, null, 2) }}</pre></div></details></div>
              </template>
            </template>
            <!-- 兼容升级前保存在 localStorage 中的旧消息结构。 -->
            <template v-else-if="item.role === 'assistant'">
              <details v-if="item.reasoning" class="reasoning"><summary>模型返回的推理内容</summary><div class="content">{{ item.reasoning }}</div></details>
              <div v-if="item.tools?.length" class="tools"><details v-for="tool in item.tools" :key="tool.key" class="tool-card" open><summary><span>⚙ {{ tool.name }}</span><em :class="tool.status">{{ tool.status === 'calling' ? '调用中' : tool.status }}</em></summary><div v-if="tool.args" class="tool-block"><label>输入参数</label><pre>{{ tool.args }}</pre></div><div v-if="tool.output" class="tool-block"><label>工具输出</label><pre>{{ tool.output }}</pre></div></details></div>
              <div class="content">{{ item.content }}</div>
            </template>
            <div v-else class="content">{{ item.content }}</div>
            <span v-if="item.role === 'assistant' && !item.blocks?.length && !item.content && ['queued', 'running', 'creating'].includes(item.status)" class="thinking">正在思考…</span>
            <p v-if="item.error" class="error">{{ item.error }}</p>
            <div v-if="item.modelError" class="run-warning" role="status">模型调用未成功：{{ ({ auth: '认证或权限异常', quota: '额度不足', transient: '暂时不可用，重试未恢复', empty_response: '连续返回空响应', generic: '模型调用异常' })[item.modelError.reason] || item.modelError.reason }}。本次显示的是降级提示。</div>
            <div v-if="item.stopReason" class="run-warning" role="status">{{ item.stopReason === 'token_capped' ? 'Token 预算达到上限，已停止后续调用。' : item.stopReason === 'loop_capped' ? '重复工具调用达到上限，已停止后续调用。' : item.stopReason }}</div>
            <details v-if="item.finalContent && (item.stopReason || item.modelError)" class="final-answer" open><summary>最终结果</summary><div class="content">{{ item.finalContent }}</div></details>
            <div v-if="item.tokenUsage" class="token-usage">本次已报告用量 · 输入 {{ item.tokenUsage.input_tokens.toLocaleString() }} · 输出 {{ item.tokenUsage.output_tokens.toLocaleString() }} · 总计 {{ item.tokenUsage.total_tokens.toLocaleString() }} Token</div>
          </div>
        </article>
      </section>
      <form class="composer" @submit.prevent="send"><div class="approval-mode"><label>工具审批 <select v-model="approvalMode" :disabled="pending || sending"><option value="request">请求批准</option><option value="auto">帮我批准</option></select></label><small>仅控制主 Agent；子 Agent 暂不审批</small></div><textarea v-model="draft" rows="3" placeholder="发送消息… Enter 发送，Shift + Enter 换行" @keydown.enter="!$event.shiftKey && !$event.isComposing && ($event.preventDefault(), send())"></textarea><div class="composer-footer"><span>{{ active?.status === 'waiting_approval' ? '请在上方批准或拒绝工具，也可停止本次执行' : pending ? '当前回答尚未结束，可刷新页面继续接收' : '同一会话自动保留上下文' }}</span><button v-if="pending" type="button" @click="cancelRun" :disabled="!active?.runId || !!cancellingRun">{{ cancellingRun === active?.runId ? '正在停止…' : '停止生成 ■' }}</button><button v-else class="primary" :disabled="!draft.trim() || sending || loading">发送 ↑</button></div></form>
    </main>
    <aside v-if="panel" class="debug-panel"><h2>调试详情</h2><label>Thread ID</label><code>{{ current?.id }}</code><label>Run ID</label><code>{{ active?.runId || '—' }}</code><label>Last-Event-ID</label><code>{{ active?.cursor || '—' }}</code><div class="actions"><button @click="query" :disabled="!active?.runId">查询状态</button><button @click="subscribe(active)" :disabled="!active?.runId || connected">重新连接</button><button @click="stop" :disabled="!connected">断开</button></div><p class="hint">断开只停止接收，后台 Run 仍继续执行。</p><pre v-if="active?.snapshot">{{ JSON.stringify(active.snapshot, null, 2) }}</pre><h3>全部接收帧（{{ active?.events?.length || 0 }}）</h3><p class="hint">最新在前，包含心跳和重放帧。展开可查看全部字段与原始 SSE。</p><details v-for="(event, index) in active?.events" :key="index" :open="event.event === 'status' || event.event === 'end'"><summary>{{ event.event }} · {{ event.id || '控制帧' }}</summary><pre>{{ JSON.stringify(event.data, null, 2) }}</pre><details v-if="event.raw"><summary>原始 SSE 帧</summary><pre>{{ event.raw }}</pre></details></details></aside>
  </div>
</template>

<style scoped>
.approval-mode { display:flex; align-items:center; justify-content:space-between; gap:12px; margin-bottom:8px; font-size:11px; }
.approval-mode select { margin-left:8px; padding:5px 8px; border:1px solid #d1decb; border-radius:6px; color:#385b40; background:#f8fbf5; }
.approval-mode small { color:#8b987f; font-size:10px; }
.account { display: flex; gap: 8px; align-items: center; font-size: 11px; }
.account span { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.account button { padding: 5px 8px; }
.account-settings { font-size: 10px; flex-shrink: 0; }
.account-settings form input { display: block; width: 100%; box-sizing: border-box; padding: 7px; margin: 6px 0; border: 1px solid #d4dfce; border-radius: 5px; }
.account-settings label { display: block; margin: 8px 0; }
.debug-panel pre { max-height: none; }
.sidebar { overflow: hidden; }
.sidebar > .brand, .sidebar > button, .sidebar > .hint { flex-shrink: 0; }
.sidebar > .hint { margin: 0; padding-top: 12px; border-top: 1px solid #dce4d8; }
.conversation-heading { display: flex; align-items: center; justify-content: space-between; margin-top: 12px; padding: 0 10px; color: #758372; font-size: 11px; }
.conversation-heading span { font-variant-numeric: tabular-nums; }
.conversation-list { display: flex; flex-direction: column; gap: 4px; flex: 1; min-height: 0; overflow-y: auto; overflow-x: hidden; padding: 2px; }
.conversation { display: flex; align-items: center; gap: 10px; width: 100%; min-width: 0; min-height: 42px; flex-shrink: 0; padding: 11px 10px; border: 1px solid transparent; border-radius: 8px; background: transparent; color: #53634f; text-align: left; transition: background 120ms, color 120ms; }
.conversation:hover { background: #e5ecdf; color: #294e37; }
.conversation.selected { background: #dce7d7; border-color: #cbdcc4; color: #254d35; font-weight: 600; }
.conversation:focus-visible { outline: 2px solid #397451; outline-offset: -2px; }
.conversation-icon { width: 16px; height: 16px; flex-shrink: 0; opacity: .7; }
.conversation-title { display: block; flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: 12px; line-height: 18px; }
@media (prefers-reduced-motion: reduce) { .conversation { transition: none; } }
</style>
