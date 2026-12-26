import { describe, expect, it } from "vitest"
import { adminErrorMessage } from "./admin"

describe("adminErrorMessage", () => {
  it("prefers the backend detail string", () => {
    expect(adminErrorMessage({ response: { data: { detail: "不能停用最后一个活跃管理员" } } }))
      .toBe("不能停用最后一个活跃管理员")
  })

  it("serializes object detail and falls back to Error.message", () => {
    expect(adminErrorMessage({ response: { data: { detail: { unavailable: ["mysql"] } } } }))
      .toBe('{"unavailable":["mysql"]}')
    expect(adminErrorMessage(new Error("boom"))).toBe("boom")
    expect(adminErrorMessage({})).toBe("请求失败")
  })
})
