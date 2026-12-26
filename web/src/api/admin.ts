import { client } from "./client"

export interface AdminUser {
  id: string
  tenant_id: string
  email: string
  name: string
  role: string
  is_active: boolean
  token_version: number
  created_at: string
}

export interface AdminInvite {
  id: string
  email: string | null
  role: string
  expires_at: string
  max_uses: number
  used_count: number
  revoked_at: string | null
  created_by: string
  created_at: string
}

export interface CreatedInvite {
  invite_id: string
  code: string
  email: string | null
  expires_in_hours: number
  max_uses: number
}

export interface OpsSwitch {
  name: string
  enabled: boolean
  reason: string | null
  updated_by?: string | null
  updated_at?: string | null
}

export interface AdminObservability {
  metrics: Record<string, any>
  alerts: string[]
  runtime?: Record<string, any>
}

export interface UserQuota {
  user_id: string
  monthly_queries?: number
  monthly_tokens?: number
  monthly_cost_micros?: number
  global_monthly_cost_micros?: number
  global_daily_cost_micros?: number
  overrides?: Record<string, number | null>
}

export interface AuditEntry {
  id: number
  actor_user_id: string
  action: string
  target_type: string | null
  target_id: string | null
  details: Record<string, any> | null
  request_id: string | null
  created_at: string
}

export const adminApi = {
  users: (q = "") => client.get<AdminUser[]>("/admin/users", { params: { q } }).then((r) => r.data),
  updateUser: (id: string, body: { is_active?: boolean; role?: string }) =>
    client.patch(`/admin/users/${id}`, body).then((r) => r.data),
  createInvite: (body: { email?: string; expires_in_hours: number; max_uses: number }) =>
    client.post<CreatedInvite>("/admin/invites", body).then((r) => r.data),
  invites: () => client.get<AdminInvite[]>("/admin/invites").then((r) => r.data),
  revokeInvite: (id: string) => client.delete(`/admin/invites/${id}`).then((r) => r.data),
  observability: () => client.get<AdminObservability>("/admin/observability").then((r) => r.data),
  switches: () => client.get<{ switches: OpsSwitch[] }>("/admin/ops-switches").then((r) => r.data.switches),
  setSwitch: (name: string, enabled: boolean, reason?: string) =>
    client.put<OpsSwitch>(`/admin/ops-switches/${name}`, { enabled, reason }).then((r) => r.data),
  audit: (limit = 30) => client.get<AuditEntry[]>("/admin/audit", { params: { limit } }).then((r) => r.data),
  getQuota: (userId: string) => client.get<UserQuota>(`/admin/users/${userId}/quota`).then((r) => r.data),
  putQuota: (userId: string, updates: Record<string, number | null>) =>
    client.put<UserQuota>(`/admin/users/${userId}/quota`, updates).then((r) => r.data),
  resetQuotaCounters: (userId: string) =>
    client.post<UserQuota>(`/admin/users/${userId}/quota/reset`).then((r) => r.data),
}

export function adminErrorMessage(e: unknown): string {
  const detail = (e as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail
  if (typeof detail === "string") return detail
  if (detail && typeof detail === "object") {
    try {
      return JSON.stringify(detail)
    } catch {
      /* fall through */
    }
  }
  return e instanceof Error ? e.message : "请求失败"
}
