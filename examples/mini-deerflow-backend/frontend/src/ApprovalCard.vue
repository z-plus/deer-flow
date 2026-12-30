<script setup>
defineProps({ approval: Object, tool: Object, live: Boolean })
const emit = defineEmits(['decide'])
const labels = { pending: '等待批准', approved: '已批准', rejected: '已拒绝', cancelled: '已取消', expired: '审批已失效' }
</script>
<template>
  <details class="approval-card output-block" :class="approval.status" open>
    <summary><strong>{{ approval.tool_name }}</strong><span>{{ approval.reason === 'timeout' ? '超时已拒绝' : labels[approval.status] }}</span></summary>
    <p v-if="approval.status === 'pending'">主 Agent 请求执行以下工具，请核对参数后决定。</p>
    <pre>{{ JSON.stringify(approval.args, null, 2) }}</pre>
    <div v-if="approval.status === 'pending' && live" class="approval-actions">
      <button class="primary" :disabled="approval.busy" @click="emit('decide', 'approve')">{{ approval.busy ? '提交中…' : '批准本次调用' }}</button>
      <button :disabled="approval.busy" @click="emit('decide', 'reject')">拒绝</button>
    </div>
    <p v-if="approval.status === 'expired'">执行已中断或结束，不能批准历史请求。</p>
    <div v-if="tool?.output" class="tool-result"><label>工具执行结果 · {{ tool.status }}</label><pre>{{ tool.output }}</pre></div>
    <details v-if="tool?.artifact"><summary>结果附件</summary><pre>{{ JSON.stringify(tool.artifact, null, 2) }}</pre></details>
    <p v-if="approval.status === 'approved' && !tool?.output" class="hint">已授权；实际执行情况以工具结果和本次运行状态为准。</p>
  </details>
</template>
<style scoped>
.approval-card{margin:14px 0;padding:14px 16px;border:1px solid #d8caa3;border-radius:12px;background:#fffdf6}.approval-card summary{display:flex;align-items:center;justify-content:space-between;gap:12px;cursor:pointer}.approval-card summary span{font-size:11px;color:#927033}.approval-card p{font-size:12px;line-height:1.7;color:#7a6b4c}.approval-card pre{white-space:pre-wrap;overflow-wrap:anywhere;max-height:360px;overflow:auto;font-size:12px;background:#f4f3e9;padding:10px;border-radius:6px}.approval-actions{display:flex;gap:8px}.approved{border-color:#c5d8bc;background:#f8fcf4}.rejected,.cancelled,.expired{border-color:#dbdcd4;background:#f8f8f4}.tool-result{border-top:1px solid #e2e2d6;margin-top:12px;padding-top:10px}.tool-result label{font-size:11px;color:#788568}
</style>
