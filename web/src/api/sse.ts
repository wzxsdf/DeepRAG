// WP-05: SSE分帧解析器 — 从streamQuery抽出的纯逻辑(可单测, 不依赖fetch/DOM).
// 语义: event:行与data:行可能落在不同网络分片; data行即事件结束(重置事件名防串扰).

export interface SseHandlers {
  onEvent: (event: string, data: string) => void
}

export interface SseParser {
  feed: (chunk: string) => void
  reset: () => void
}

export function createSseParser(handlers: SseHandlers): SseParser {
  let buffer = ""
  let evt = ""
  const consume = (text: string) => {
    buffer += text
    const lines = buffer.split("\n")
    buffer = lines.pop() || ""
    for (const line of lines) {
      if (line.startsWith("event:")) evt = line.slice(6).trim()
      else if (line.startsWith("data:")) {
        handlers.onEvent(evt, line.slice(5).trim())
        evt = "" // SSE语义: data行即事件结束, 重置防串扰下一事件
      }
    }
  }
  return {
    feed: consume,
    reset: () => {
      buffer = ""
      evt = ""
    },
  }
}
