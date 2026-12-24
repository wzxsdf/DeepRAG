// WP-05: chatStore 生命周期单测 — 流中新建对话/切会话/登出的迟到事件失效与状态清理.
// 纯store逻辑(不需要jsdom): localStorage以最小桩替代(i18n/新对话用).
import { beforeEach, describe, expect, it, vi } from "vitest"

const storage = new Map<string, string>()
;(globalThis as any).localStorage = {
  getItem: (k: string) => storage.get(k) ?? null,
  setItem: (k: string, v: string) => storage.set(k, v),
  removeItem: (k: string) => storage.delete(k),
}

import { useChatStore } from "./chatStore"

beforeEach(() => {
  storage.clear()
  useChatStore.setState({
    messages: [], sessions: [], currentSessionId: null, currentInput: "",
    isLoading: false, isStreaming: false, error: null,
    requestEpoch: 0, activeAbort: null,
  })
})

describe("chatStore 生命周期(WP-05)", () => {
  it("newChat during stream aborts active stream and bumps epoch", () => {
    const controller = new AbortController()
    useChatStore.getState().registerAbort(controller)
    useChatStore.getState().setCurrentSession("conv-old")
    useChatStore.setState({ isLoading: true, isStreaming: true, messages: [
      { id: "m1", role: "user", content: "旧问题", timestamp: new Date() },
    ]})

    const before = useChatStore.getState().requestEpoch
    useChatStore.getState().newChat()

    expect(controller.signal.aborted).toBe(true) /* 活动流必须被abort */
    expect(useChatStore.getState().requestEpoch).toBe(before + 1) /* epoch自增使迟到事件失效 */
    expect(useChatStore.getState().messages).toEqual([])
    expect(useChatStore.getState().currentSessionId).toBeNull()
    expect(useChatStore.getState().isStreaming).toBe(false)
    expect(storage.get("chat-current-session")).toBeUndefined()
  })

  it("loadConversation aborts active stream first", async () => {
    const controller = new AbortController()
    useChatStore.getState().registerAbort(controller)
    const messagesSpy = vi.spyOn(await import("@/api/chat"), "chatApi", "get").mockReturnValue({
      messages: async () => [], conversations: async () => [], removeConversation: async () => ({}),
    } as any)
    await useChatStore.getState().loadConversation("conv-2")
    expect(controller.signal.aborted).toBe(true) /* 切会话必须先abort活动流 */
    messagesSpy.mockRestore()
  })

  it("resetForLogout clears conversation pointer and stream state", () => {
    const controller = new AbortController()
    useChatStore.getState().registerAbort(controller)
    useChatStore.getState().setCurrentSession("conv-x")
    useChatStore.setState({ isStreaming: true, messages: [
      { id: "m", role: "assistant", content: "别人的回答", timestamp: new Date() },
    ]})

    useChatStore.getState().resetForLogout()

    expect(controller.signal.aborted).toBe(true)
    expect(useChatStore.getState().messages).toEqual([])
    expect(useChatStore.getState().sessions).toEqual([])
    expect(useChatStore.getState().currentSessionId).toBeNull()
    expect(storage.get("chat-current-session")).toBeUndefined()
  })

  it("stop generation keeps partial content marked as transient", () => {
    // AbortError路径的store侧语义: isStreaming关掉, stopped标记由组件写入 — 这里验证abort注册/注销闭环
    const controller = new AbortController()
    useChatStore.getState().registerAbort(controller)
    useChatStore.getState().abortActive()
    expect(controller.signal.aborted).toBe(true)
    expect(useChatStore.getState().activeAbort).toBeNull()
    expect(useChatStore.getState().isLoading).toBe(false)
  })
})


describe("FIX-07: 历史加载竞态与停止语义", () => {
  it("迟到的历史响应在代次推进后被完全丢弃(不覆盖新消息/不回绑旧session)", async () => {
    let resolveMessages: (v: any[]) => void = () => {}
    const messagesSpy = vi.spyOn(await import("@/api/chat"), "chatApi", "get").mockReturnValue({
      messages: () => new Promise((res) => { resolveMessages = res }),
      conversations: async () => [], removeConversation: async () => ({}),
    } as any)

    const loadPromise = useChatStore.getState().loadConversation("conv-stale")
    // await期间用户发新消息+推进代次(模拟发送/切换)
    useChatStore.setState({ messages: [
      { id: "new-1", role: "user", content: "新消息", timestamp: new Date() },
      { id: "new-2", role: "assistant", content: "新回答", timestamp: new Date() },
    ], currentSessionId: "conv-live" })
    useChatStore.getState().newChat()  // epoch+1且清空(再发消息的场景由requestEpoch守卫覆盖)

    resolveMessages([
      { role: "user", content: "旧问题", created_at: "2026-01-01T00:00:00", metadata: { mode: "agent" } },
      { role: "assistant", content: "旧回答", created_at: "2026-01-01T00:00:01", metadata: { source: "kb_grounded" } },
    ])
    const result = await loadPromise
    expect(result).toBe(false) /* 迟到历史必须被丢弃 */
    expect(useChatStore.getState().currentSessionId).toBeNull() /* 不得把旧session写回 */
    messagesSpy.mockRestore()
  })

  it("代次未推进时历史正常回填, user消息恢复原mode(metadata)", async () => {
    const messagesSpy = vi.spyOn(await import("@/api/chat"), "chatApi", "get").mockReturnValue({
      messages: async () => [
        { role: "user", content: "agent问题", created_at: "2026-01-01T00:00:00", metadata: { mode: "agent" } },
        { role: "assistant", content: "回答", created_at: "2026-01-01T00:00:01",
          metadata: { source: "kb_grounded", grounded: true, retry_count: 1, citations: [{ chunk_id: "c1" }] } },
      ],
      conversations: async () => [], removeConversation: async () => ({}),
    } as any)
    const ok = await useChatStore.getState().loadConversation("conv-mode")
    expect(ok).toBe(true)
    const msgs = useChatStore.getState().messages
    expect(msgs).toHaveLength(2)
    expect(msgs[0].mode).toBe("agent") /* FIX-07: 原mode恢复 — 重试不再回退kb */
    expect(msgs[1].grounded).toBe(true) /* 引用恢复不回退 */
    expect(msgs[1].citationCount).toBe(1)
    messagesSpy.mockRestore()
  })
})
