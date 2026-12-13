<script setup>
import { computed } from 'vue'
const props = defineProps({ task: { type: Object, required: true } })
const labels = { pending: '等待执行', running: '执行中', completed: '已完成', failed: '执行失败', cancelled: '已取消', timed_out: '已超时', interrupted: '执行中断' }
const stopLabel = computed(() => ({ turn_capped: '达到子任务轮次上限，返回已有结果。', token_capped: '达到子任务 Token 预算，返回已有结果。', loop_capped: '重复调用达到上限，已停止。', graph_capped: '图执行达到安全上限。' })[props.task.stopReason] || props.task.stopReason)
function pretty(value) { return typeof value === 'string' ? value : JSON.stringify(value, null, 2) }
</script>

<template>
  <details class="subagent-card output-block" :class="task.status" open>
    <summary class="subagent-heading">
      <span class="subagent-mark" aria-hidden="true">◈</span>
      <span class="subagent-title"><strong>子任务</strong><small>{{ task.subagentType || 'general-purpose' }}<template v-if="task.modelName"> · {{ task.modelName }}</template></small></span>
      <span class="subagent-status" role="status">{{ labels[task.status] || task.status }}</span>
    </summary>
    <div class="subagent-body">
      <p class="subagent-description">{{ task.description || '独立子任务' }}</p>
      <div class="subagent-meta"><span>{{ task.steps.length }}<template v-if="task.totalMessages > task.steps.length"> / {{ task.totalMessages }}</template> 个步骤</span><span v-if="task.usage">累计 {{ task.usage.total_tokens.toLocaleString() }} Token</span><span v-else>尚无用量报告</span></div>
      <ol v-if="task.steps.length" class="subagent-steps">
        <li v-for="step in task.steps" :key="step.index">
          <details class="subagent-step">
            <summary><span>{{ step.index }}.</span> {{ step.message.type === 'tool' ? `工具结果 · ${step.message.name || '工具'}` : '模型步骤' }}<em v-if="step.message.status === 'error'">失败</em></summary>
            <div v-if="step.message.content" class="subagent-step-text">{{ step.message.content }}</div>
            <p v-if="step.message.truncated" class="hint">步骤文本为截断预览。</p>
            <div v-for="(call, index) in step.message.tool_calls || []" :key="call.id || index" class="subagent-call">
              <label>模型提出调用 · {{ call.name }}</label><pre>{{ pretty(call.args) }}</pre><p v-if="call.args_truncated" class="hint">参数为截断预览；调用是否执行请查看后续工具结果。</p>
            </div>
          </details>
        </li>
      </ol>
      <p v-else class="hint">{{ task.status === 'pending' ? '任务已接收，等待可用执行容量或首个步骤。' : '没有收到可展示的步骤。' }}</p>
      <div v-if="task.result != null && task.result !== ''" class="subagent-result"><label>子任务结果</label><div class="content">{{ pretty(task.result) }}</div></div>
      <p v-if="task.error" class="error" role="alert">{{ task.error }}</p>
      <p v-if="task.stopReason" class="subagent-stop">{{ stopLabel }}</p>
      <p v-if="task.usage" class="hint">输入 {{ task.usage.input_tokens.toLocaleString() }} · 输出 {{ task.usage.output_tokens.toLocaleString() }} · 会话总用量以主回答汇总为准。</p>
      <details class="subagent-identifiers"><summary>执行标识</summary><code>工具调用：{{ task.toolCallId }}</code><code>子执行：{{ task.executionId }}</code></details>
    </div>
  </details>
</template>

<style scoped>
.subagent-card { margin: 14px 0; border: 1px solid #d8e3d3; border-radius: 12px; background: #fbfdf9; overflow: hidden; }
.subagent-heading { display: flex; align-items: center; gap: 10px; padding: 13px 15px; list-style: none; }
.subagent-heading::-webkit-details-marker { display: none; }
.subagent-mark { display: grid; place-items: center; width: 30px; height: 30px; border-radius: 8px; background: #e7efe2; color: #306047; flex-shrink: 0; }
.subagent-title { display: flex; flex: 1; min-width: 0; flex-direction: column; gap: 3px; }
.subagent-title strong { font-size: 13px; }.subagent-title small { color: #849078; font-size: 10px; overflow-wrap: anywhere; }
.subagent-status { border-radius: 99px; padding: 4px 8px; background: #e7efe2; color: #53714b; font-size: 10px; white-space: nowrap; }
.failed .subagent-status,.timed_out .subagent-status { background: #fbe7df; color: #9b4b33; }
.cancelled .subagent-status,.interrupted .subagent-status { background: #eceee8; color: #737c6c; }
.running .subagent-status { background: #e1f1e7; color: #2c7152; }
.subagent-body { border-top: 1px solid #e7ece2; padding: 12px 15px; }.subagent-description { margin: 0 0 10px; line-height: 1.7; font-size: 13px; white-space: pre-wrap; overflow-wrap: anywhere; }
.subagent-meta { display: flex; flex-wrap: wrap; gap: 12px; font-size: 10px; color: #849078; }
.subagent-steps { list-style: none; padding: 0; margin: 12px 0; }.subagent-step { border-top: 1px solid #e8ede3; }.subagent-step summary { padding: 9px 0; font-size: 11px; }.subagent-step summary span { color: #91a083; margin-right: 5px; }.subagent-step em { margin-left: 8px; color: #a43e35; font-size: 10px; font-style: normal; }
.subagent-step-text { white-space: pre-wrap; overflow-wrap: anywhere; font-size: 12px; line-height: 1.8; }.subagent-call label,.subagent-result label { display: block; margin-top: 10px; font-size: 10px; color: #829077; }.subagent-call pre { margin: 6px 0; }
.subagent-result { border-top: 1px solid #e7ece2; padding-top: 2px; }.subagent-result .content { font-size: 13px; margin-top: 6px; }.subagent-stop { font-size: 11px; color: #8b672c; }
.subagent-identifiers summary { padding: 6px 0; color: #8c9981; font-size: 10px; }.subagent-identifiers code { display: block; font-size: 10px; color: #8c9981; overflow-wrap: anywhere; margin: 4px 0; }
</style>
