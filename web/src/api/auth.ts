import { client } from "./client"

export interface AuthUser {
  id: string
  email: string
  name: string
  tenant_id: string
  role?: string
}

export interface AuthResp {
  token: string
  user: AuthUser
}

// MCP接入令牌(20261206): 长效(默认90天), 单活 — 重新生成即旧令牌失效; 令牌只在签发响应里出现一次
export interface McpTokenResp {
  token: string
  expires_at: string
}

export interface McpTokenStatus {
  active: boolean
  expires_at: string | null
  expire_days: number
}

export const authApi = {
  register: (data: { email: string; password: string; name?: string }) =>
    client.post<AuthResp>("/auth/register", data).then((r) => r.data),
  login: (data: { email: string; password: string }) =>
    client.post<AuthResp>("/auth/login", data).then((r) => r.data),
  me: () => client.get("/auth/me").then((r) => r.data),
  mcpTokenCreate: () => client.post<McpTokenResp>("/auth/mcp-token").then((r) => r.data),
  mcpTokenStatus: () => client.get<McpTokenStatus>("/auth/mcp-token").then((r) => r.data),
}
