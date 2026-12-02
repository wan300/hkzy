import type { Step } from './types'
export async function streamQuestion(
  body: unknown,
  signal: AbortSignal,
  onStep: (i: number, s: Step) => void,
) {
  const r = await fetch('/api/ask', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-QA-Request': '1' },
    body: JSON.stringify(body),
    signal,
  })
  if (!r.ok || !r.body) {
    const p = await r.json().catch(() => ({}))
    throw Object.assign(
      Error(typeof p.detail === 'string' ? p.detail : '问题或数据源无效。'),
      { retrySameRequest: r.status >= 500 },
    )
  }
  const reader = r.body.getReader(),
    decoder = new TextDecoder()
  let buffer = ''
  try {
    while (true) {
      const { value, done } = await reader.read()
      buffer += decoder.decode(value, { stream: !done })
      let end: number
      while ((end = buffer.indexOf('\n\n')) >= 0) {
        const block = buffer.slice(0, end)
        buffer = buffer.slice(end + 2)
        const lines = block.split('\n'),
          event = lines
            .find((l) => l.startsWith('event:'))
            ?.slice(6)
            .trim()
        const data = JSON.parse(
          lines
            .filter((l) => l.startsWith('data:'))
            .map((l) => l.slice(5))
            .join('\n'),
        )
        if (event === 'step') onStep(data.index, data)
        if (event === 'error')
          throw Object.assign(Error(data.message), {
            source: data.source,
            local: data.local,
            execution: data.execution,
          })
        if (event === 'result' && data.session_id)
          return String(data.session_id)
      }
      if (done) break
    }
  } finally {
    reader.releaseLock()
  }
  throw Object.assign(Error('连接已中断，可重新发送以获取本次查询结果。'), {
    retrySameRequest: true,
  })
}
