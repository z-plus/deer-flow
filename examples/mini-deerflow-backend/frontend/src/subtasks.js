// 示例：started → running(step1, usage100) → running(step2, usage200) → completed。
// 累计用量是200而不是300；重放step2不再追加；终态后的旧running不倒退状态。
// 参照 DeerFlow core/tasks/lifecycle.ts，本项目保留自己的轻量事件契约。
const statuses = {
  task_started: 'pending', task_running: 'running', task_completed: 'completed',
  task_failed: 'failed', task_cancelled: 'cancelled', task_timed_out: 'timed_out',
}
const terminal = new Set(['completed', 'failed', 'cancelled', 'timed_out'])
const isRecord = value => value && typeof value === 'object' && !Array.isArray(value)
const hasText = value => typeof value === 'string' && value.trim().length > 0

function normalizeUsage(value) {
  const keys = ['input_tokens', 'output_tokens', 'total_tokens']
  if (!isRecord(value) || !keys.every(k => Number.isSafeInteger(value[k]) && value[k] >= 0)) return null
  return Object.fromEntries(keys.map(k => [k, value[k]]))
}

export function applyTaskEvent(reply, data) {
  if (!isRecord(data) || !Object.hasOwn(statuses, data.type) || !hasText(data.task_id) || !hasText(data.execution_id)) return null
  if (data.run_id && reply.runId && data.run_id !== reply.runId) return null
  const runId = data.run_id || reply.runId || ''
  const key = JSON.stringify([runId, data.task_id, data.execution_id])
  reply.subtasks ||= []
  let task = reply.subtasks.find(t => t.key === key)
  if (!task) {
    task = { key, runId, toolCallId: data.task_id, executionId: data.execution_id, status: 'pending', description: '', subagentType: '', modelName: '', steps: [], usage: null, sequence: 0, totalMessages: 0, result: null, error: '', stopReason: '', interrupted: false }
    reply.subtasks.push(task)
  }
  // 缺失的 started 不阻止恢复卡片；后续步骤或终态本身也携带基本信息。
  if (!task.description && hasText(data.description)) task.description = data.description
  if (!task.subagentType && hasText(data.subagent_type)) task.subagentType = data.subagent_type
  if (!task.modelName && hasText(data.model_name)) task.modelName = data.model_name
  const sequence = Number.isSafeInteger(data.sequence) && data.sequence > 0 ? data.sequence : 0
  const stale = sequence > 0 && sequence <= task.sequence
  if (data.type === 'task_running' && Number.isSafeInteger(data.message_index) && data.message_index > 0 && isRecord(data.message)) {
    // 即便终态先到，迟来的缺失步骤仍可补齐；同索引只保留一份。
    if (!task.steps.some(step => step.index === data.message_index)) {
      task.steps.push({ index: data.message_index, message: structuredClone(data.message) })
      task.steps.sort((a, b) => a.index - b.index)
    }
  }
  if (Number.isSafeInteger(data.total_messages) && data.total_messages >= 0) task.totalMessages = Math.max(task.totalMessages, data.total_messages)
  // 首个真实终态生效后，任何旧/重复事件都不能改写结果、用量或状态。
  if (!terminal.has(task.status) && !stale) {
    const next = statuses[data.type]
    if (terminal.has(next)) {
      task.status = next
      task.result = data.result ?? null
      task.error = typeof data.error === 'string' ? data.error : ''
      task.stopReason = typeof data.stop_reason === 'string' ? data.stop_reason : ''
      task.interrupted = false
    } else if (!task.interrupted && !(task.status === 'running' && next === 'pending')) {
      task.status = next
    }
    const usage = normalizeUsage(data.usage)
    if (usage) task.usage = usage // 快照替换，不能逐事件相加
  }
  task.sequence = Math.max(task.sequence, sequence)
  return task
}

export function interruptUnfinishedTasks(reply) {
  for (const task of reply.subtasks || []) {
    if (terminal.has(task.status)) continue
    task.interrupted = true
    task.status = 'interrupted'
    task.error = '父执行已结束，未收到子任务终态；保留已接收的步骤。'
  }
}

export function hasSubtask(reply, tool) {
  return tool.name === 'task' && (reply.subtasks || []).some(t => t.toolCallId === tool.id)
}
