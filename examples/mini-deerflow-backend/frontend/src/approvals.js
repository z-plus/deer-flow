// 主工具审批是授权结果，不等于工具执行成功；实际结果仍来自 tool 事件。
const states = new Set(['pending', 'approved', 'rejected', 'cancelled'])
export function applyApproval(reply, data, authoritative = false) {
  if (!data || typeof data !== 'object' || !states.has(data.status) || typeof data.approval_id !== 'string' || typeof data.fingerprint !== 'string') return null
  if (data.run_id !== reply.runId) return null
  reply.approvals ||= []
  let record = reply.approvals.find(a => a.approval_id === data.approval_id)
  if (!record) {
    record = { ...structuredClone(data), busy: false }
    reply.approvals.push(record)
    reply.blocks ||= []
    reply.blocks.push({ key: `approval-${record.approval_id}`, type: 'approval', approval: record })
  } else if (authoritative || record.status === 'pending' || data.status !== 'pending') {
    Object.assign(record, structuredClone(data))
  }
  return record
}

export function expireApprovals(reply) {
  for (const a of reply.approvals || []) if (a.status === 'pending') a.status = 'expired'
}

export function hasApproval(reply, tool) {
  return (reply.approvals || []).some(a => a.tool_call_id === tool.id)
}
