// WP-05: SSE分帧解析器单测 — 事件名与data跨网络分片 / 一片多事件 / data行重置事件名防串扰.
import { describe, expect, it } from "vitest"
import { createSseParser } from "./sse"

describe("createSseParser", () => {
  it("parses complete events in one chunk", () => {
    const events: [string, string][] = []
    const p = createSseParser({ onEvent: (e, d) => events.push([e, d]) })
    p.feed('event: token\ndata: {"text":"你"}\n\nevent: token\ndata: {"text":"好"}\n\n')
    expect(events).toEqual([["token", '{"text":"你"}'], ["token", '{"text":"好"}']])
  })

  it("keeps event name across chunk boundary", () => {
    const events: [string, string][] = []
    const p = createSseParser({ onEvent: (e, d) => events.push([e, d]) })
    p.feed("event: done")           // 事件名先行, data行落在下一分片
    p.feed('\ndata: {"answer":"a"}\n\n')
    expect(events).toEqual([["done", '{"answer":"a"}']])
  })

  it("keeps partial data line in buffer until newline", () => {
    const events: [string, string][] = []
    const p = createSseParser({ onEvent: (e, d) => events.push([e, d]) })
    p.feed('event: token\ndata: {"text":"半截')
    expect(events).toEqual([])       // 未结束不派发
    p.feed('截"}\n\n')
    expect(events).toEqual([["token", '{"text":"半截截"}']])
  })

  it("resets event name after data line (no crosstalk)", () => {
    const events: [string, string][] = []
    const p = createSseParser({ onEvent: (e, d) => events.push([e, d]) })
    p.feed('event: step\ndata: {"n":1}\ndata: {"n":2}\n\n')
    // 第二个data行没有event:前缀 → 事件名为空(不沿用step)
    expect(events).toEqual([["step", '{"n":1}'], ["", '{"n":2}']])
  })
})
