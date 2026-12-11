// 只累计消息保存的 Run 汇总，不累计 SSE 分片，避免续传或重放重复计数。
export function conversationTokenUsage(messages = []) {
  const total = { input_tokens: 0, output_tokens: 0, total_tokens: 0, reported: 0, missing: 0 }
  for (const message of messages) {
    if (message.role !== 'assistant') continue
    const usage = message.tokenUsage
    if (!usage || !['input_tokens', 'output_tokens', 'total_tokens'].every(key => Number.isSafeInteger(usage[key]) && usage[key] >= 0)) {
      total.missing++
      continue
    }
    total.reported++
    for (const key of ['input_tokens', 'output_tokens', 'total_tokens']) total[key] += usage[key]
  }
  return total
}
