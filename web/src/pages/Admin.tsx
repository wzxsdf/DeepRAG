import { useEffect, useState } from "react"
import { useQuery, useQueryClient } from "@tanstack/react-query"
import { Activity, RefreshCw, ShieldAlert, ShieldOff, ShieldCheck, Ticket, Users } from "lucide-react"
import { adminApi, adminErrorMessage, type AdminInvite, type AdminUser, type OpsSwitch } from "@/api/admin"
import { useAuthStore } from "@/store/authStore"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card"
import { Input } from "@/components/ui/input"
import { cn } from "@/lib/utils"

function fmtDate(v: string | null | undefined): string {
  if (!v) return "-"
  return String(v).replace("T", " ").slice(0, 19)
}

function money(micros: unknown): string {
  return `¥${(Number(micros || 0) / 1_000_000).toFixed(4)}`
}

function errText(e: unknown): string {
  return adminErrorMessage(e)
}

const QUOTA_FIELDS = [
  { key: "monthly_queries", label: "月查询数" },
  { key: "monthly_tokens", label: "月 token 数" },
  { key: "monthly_cost_micros", label: "月费用上限（微元）" },
  { key: "max_documents", label: "文档数上限" },
  { key: "max_storage_bytes", label: "存储上限（bytes）" },
] as const

export default function Admin() {
  const me = useAuthStore((s) => s.user)
  const isAdmin = me?.role === "admin"
  const qc = useQueryClient()
  const [q, setQ] = useState("")
  const [message, setMessage] = useState("")
  const [tone, setTone] = useState<"ok" | "err">("ok")
  const [reason, setReason] = useState("")
  const [invEmail, setInvEmail] = useState("")
  const [invHours, setInvHours] = useState("24")
  const [invUses, setInvUses] = useState("1")
  const [createdCode, setCreatedCode] = useState("")
  const [quotaUserId, setQuotaUserId] = useState<string | null>(null)
  const [quotaForm, setQuotaForm] = useState<Record<string, string>>({})

  const usersQ = useQuery({ queryKey: ["admin", "users", q], queryFn: () => adminApi.users(q), enabled: isAdmin, retry: 1 })
  const invitesQ = useQuery({ queryKey: ["admin", "invites"], queryFn: adminApi.invites, enabled: isAdmin, retry: 1 })
  const obsQ = useQuery({ queryKey: ["admin", "observability"], queryFn: adminApi.observability, enabled: isAdmin, retry: 1, refetchInterval: 30000 })
  const switchesQ = useQuery({ queryKey: ["admin", "switches"], queryFn: adminApi.switches, enabled: isAdmin, retry: 1 })
  const auditQ = useQuery({ queryKey: ["admin", "audit"], queryFn: () => adminApi.audit(30), enabled: isAdmin, retry: 1 })
  const quotaQ = useQuery({
    queryKey: ["admin", "quota", quotaUserId],
    queryFn: () => adminApi.getQuota(quotaUserId as string),
    enabled: isAdmin && !!quotaUserId,
    retry: 1,
  })

  useEffect(() => {
    if (!quotaQ.data) return
    const ov = quotaQ.data.overrides ?? {}
    const next: Record<string, string> = {}
    for (const f of QUOTA_FIELDS) {
      const v = ov[f.key]
      next[f.key] = v === null || v === undefined ? "" : String(v)
    }
    setQuotaForm(next)
  }, [quotaQ.data])

  const refresh = () => {
    void qc.invalidateQueries({ queryKey: ["admin"] })
  }

  async function run(fn: () => Promise<unknown>, okText: string) {
    try {
      await fn()
      setTone("ok")
      setMessage(okText)
      refresh()
    } catch (e) {
      setTone("err")
      setMessage(errText(e))
    }
  }

  async function createInvite() {
    try {
      const created = await adminApi.createInvite({
        email: invEmail.trim() || undefined,
        expires_in_hours: Math.max(1, Number(invHours) || 24),
        max_uses: Math.max(1, Number(invUses) || 1),
      })
      setCreatedCode(created.code)
      setTone("ok")
      setMessage("邀请码已创建；明文只显示这一次")
      refresh()
    } catch (e) {
      setTone("err")
      setMessage(errText(e))
    }
  }

  async function saveQuota() {
    if (!quotaUserId) return
    const updates: Record<string, number | null> = {}
    for (const f of QUOTA_FIELDS) {
      const raw = (quotaForm[f.key] ?? "").trim()
      if (raw === "") {
        updates[f.key] = null
        continue
      }
      const n = Number(raw)
      if (!Number.isFinite(n) || n < 0) {
        setTone("err")
        setMessage(`${f.label} 必须是非负数字（留空表示恢复系统默认）`)
        return
      }
      updates[f.key] = Math.floor(n)
    }
    await run(() => adminApi.putQuota(quotaUserId, updates), "用户配额已保存")
  }

  if (!isAdmin) {
    return (
      <div className="flex h-full items-center justify-center p-6">
        <Card className="max-w-md">
          <CardContent className="flex flex-col items-center gap-3 p-8 text-center">
            <ShieldAlert className="h-10 w-10 text-destructive" />
            <div className="text-lg font-semibold">需要管理员权限</div>
            <div className="text-sm text-muted-foreground">当前账号 ({me?.email ?? "未登录"}) 不是管理员，无法访问管理后台。</div>
          </CardContent>
        </Card>
      </div>
    )
  }

  const obs = obsQ.data
  const metrics = (obs?.metrics ?? {}) as Record<string, any>
  const alerts = obs?.alerts ?? []
  const users: AdminUser[] = usersQ.data ?? []
  const invites: AdminInvite[] = invitesQ.data ?? []
  const switches: OpsSwitch[] = switchesQ.data ?? []
  const modelSwitch = switches.find((s) => s.name === "model_calls")
  const backup = (metrics.backup ?? {}) as Record<string, any>
  const quotaUser = users.find((u) => u.id === quotaUserId) ?? null

  return (
    <div className="h-full overflow-auto p-6">
      <div className="mx-auto flex max-w-6xl flex-col gap-5">
        <div className="flex items-center justify-between">
          <div>
            <h1 className="text-2xl font-bold">管理后台</h1>
            <p className="mt-1 text-sm text-muted-foreground">用户 / 邀请码 / 运行状态 / 紧急开关 / 审计</p>
          </div>
          <Button variant="outline" size="sm" onClick={refresh}>
            <RefreshCw className="h-3.5 w-3.5" /> 刷新
          </Button>
        </div>

        {message && (
          <div className={cn("rounded-md border px-3 py-2 text-sm",
            tone === "ok" ? "border-emerald-500/40 bg-emerald-500/10 text-emerald-700" : "border-destructive/50 bg-destructive/10 text-destructive")}>
            {message}
          </div>
        )}

        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2 text-base"><Activity className="h-4 w-4" /> 运行状态</CardTitle>
          </CardHeader>
          <CardContent className="space-y-4">
            {obsQ.isLoading ? (
              <div className="text-sm text-muted-foreground">加载中…</div>
            ) : obsQ.isError ? (
              <div className="text-sm text-destructive">加载失败：{errText(obsQ.error)}</div>
            ) : (
              <>
                <div className="flex flex-wrap items-center gap-2">
                  <span className="text-sm text-muted-foreground">告警：</span>
                  {alerts.length === 0 ? <Badge variant="success">无告警</Badge> :
                    alerts.map((a, i) => <Badge key={i} variant="destructive">{a}</Badge>)}
                </div>
                <div className="grid grid-cols-2 gap-3 md:grid-cols-4">
                  {[
                    ["全站日费用", money(metrics.global_daily_cost_micros)],
                    ["全站月费用", money(metrics.global_monthly_cost_micros)],
                    ["最老任务等待(s)", String(metrics.jobs_oldest_active_age_seconds ?? "-")],
                    ["最近1小时失败", String(metrics.failed_jobs_last_hour ?? "-")],
                    ["过期租约", String(metrics.expired_running_leases ?? "-")],
                    ["worker 心跳(s)", metrics.worker_heartbeat_age_seconds == null ? "缺失" : String(metrics.worker_heartbeat_age_seconds)],
                    ["备份", backup.ok ? `OK · ${backup.age_hours ?? "-"}h` : String(backup.reason ?? "异常")],
                    ["HTTP 请求", String(obs?.runtime?.http?.requests_total ?? "-")],
                  ].map(([label, value]) => (
                    <div key={label} className="rounded-md border px-3 py-2">
                      <div className="text-xs text-muted-foreground">{label}</div>
                      <div className="mt-1 truncate text-sm font-semibold" title={value}>{value}</div>
                    </div>
                  ))}
                </div>
              </>
            )}
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2 text-base">
              {modelSwitch?.enabled ? <ShieldOff className="h-4 w-4 text-destructive" /> : <ShieldCheck className="h-4 w-4 text-emerald-600" />}
              模型调用紧急开关
            </CardTitle>
          </CardHeader>
          <CardContent className="space-y-3">
            <div className="flex flex-wrap items-center gap-3">
              <Badge variant={modelSwitch?.enabled ? "destructive" : "success"}>
                {modelSwitch?.enabled ? "已停用模型调用" : "模型调用正常"}
              </Badge>
              {modelSwitch?.reason && <span className="text-sm text-muted-foreground">原因：{modelSwitch.reason}</span>}
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <Input className="max-w-sm" placeholder="停用/恢复原因（可选，写审计）" value={reason} onChange={(e) => setReason(e.target.value)} />
              <Button
                variant={modelSwitch?.enabled ? "outline" : "destructive"}
                onClick={() => run(
                  () => adminApi.setSwitch("model_calls", !modelSwitch?.enabled, reason.trim() || undefined),
                  modelSwitch?.enabled ? "已恢复模型调用" : "已停用全部付费模型调用",
                )}
              >
                {modelSwitch?.enabled ? "恢复模型调用" : "紧急停用模型调用"}
              </Button>
            </div>
            <div className="text-xs text-muted-foreground">
              停用后 /query、/query/stream 在预扣与模型调用前返回 503，worker 不再认领新任务；已开始的请求/任务不会中断。写入 ops_switch.update 审计。
            </div>
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2 text-base"><Users className="h-4 w-4" /> 用户</CardTitle>
          </CardHeader>
          <CardContent className="space-y-3">
            <div className="flex items-center gap-2">
              <Input className="max-w-xs" placeholder="按邮箱/姓名搜索" value={q} onChange={(e) => setQ(e.target.value)} />
            </div>
            {usersQ.isError && <div className="text-sm text-destructive">加载失败：{errText(usersQ.error)}</div>}
            <div className="overflow-auto">
              <table className="w-full text-left text-sm">
                <thead className="text-xs text-muted-foreground">
                  <tr className="border-b">
                    <th className="py-2 pr-3">邮箱 / 姓名</th>
                    <th className="py-2 pr-3">角色</th>
                    <th className="py-2 pr-3">状态</th>
                    <th className="py-2 pr-3">创建时间</th>
                    <th className="py-2">操作</th>
                  </tr>
                </thead>
                <tbody>
                  {users.map((u) => (
                    <tr key={u.id} className="border-b last:border-0">
                      <td className="py-2 pr-3">
                        <div className="font-medium">{u.email}</div>
                        <div className="text-xs text-muted-foreground">{u.name || "-"} · {u.id.slice(0, 8)}…</div>
                      </td>
                      <td className="py-2 pr-3"><Badge variant={u.role === "admin" ? "planned" : "secondary"}>{u.role}</Badge></td>
                      <td className="py-2 pr-3"><Badge variant={u.is_active ? "success" : "destructive"}>{u.is_active ? "启用" : "停用"}</Badge></td>
                      <td className="py-2 pr-3 whitespace-nowrap text-xs text-muted-foreground">{fmtDate(u.created_at)}</td>
                      <td className="py-2">
                        <div className="flex flex-wrap gap-1.5">
                          <Button size="sm" variant="outline"
                            onClick={() => run(() => adminApi.updateUser(u.id, { is_active: !u.is_active }),
                              u.is_active ? `已停用 ${u.email}` : `已启用 ${u.email}`)}>
                            {u.is_active ? "停用" : "启用"}
                          </Button>
                          <Button size="sm" variant="ghost"
                            onClick={() => run(() => adminApi.updateUser(u.id, { role: u.role === "admin" ? "user" : "admin" }),
                              u.role === "admin" ? `已降级为普通用户 ${u.email}` : `已设为管理员 ${u.email}`)}>
                            {u.role === "admin" ? "设为普通用户" : "设为管理员"}
                          </Button>
                          <Button size="sm" variant="ghost" onClick={() => setQuotaUserId(u.id)}>
                            配额
                          </Button>
                        </div>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
              {!usersQ.isLoading && users.length === 0 && <div className="py-3 text-sm text-muted-foreground">没有匹配的用户</div>}
            </div>
            <div className="text-xs text-muted-foreground">不能停用/降级最后一个活跃管理员；停用会取消该用户的入库任务并撤销旧 JWT/MCP。</div>
          </CardContent>
        </Card>

        {quotaUser && (
          <Card>
            <CardHeader>
              <CardTitle className="text-base">用户配额：{quotaUser.email}</CardTitle>
            </CardHeader>
            <CardContent className="space-y-4">
              {quotaQ.isLoading ? (
                <div className="text-sm text-muted-foreground">加载中…</div>
              ) : quotaQ.isError ? (
                <div className="text-sm text-destructive">加载失败：{errText(quotaQ.error)}</div>
              ) : (
                <>
                  <div className="grid grid-cols-2 gap-3 md:grid-cols-4">
                    {[
                      ["当前月查询", String(quotaQ.data?.monthly_queries ?? 0)],
                      ["当前月 token", String(quotaQ.data?.monthly_tokens ?? 0)],
                      ["当前月费用", money(quotaQ.data?.monthly_cost_micros)],
                      ["全站月/日费用", `${money(quotaQ.data?.global_monthly_cost_micros)} / ${money(quotaQ.data?.global_daily_cost_micros)}`],
                    ].map(([label, value]) => (
                      <div key={label} className="rounded-md border px-3 py-2">
                        <div className="text-xs text-muted-foreground">{label}</div>
                        <div className="mt-1 text-sm font-semibold">{value}</div>
                      </div>
                    ))}
                  </div>
                  <div className="grid grid-cols-2 gap-3 md:grid-cols-5">
                    {QUOTA_FIELDS.map((f) => (
                      <div key={f.key}>
                        <div className="mb-1 text-xs text-muted-foreground">{f.label}</div>
                        <Input type="number" min={0} placeholder="默认（留空）" value={quotaForm[f.key] ?? ""}
                          onChange={(e) => setQuotaForm((prev) => ({ ...prev, [f.key]: e.target.value }))} />
                      </div>
                    ))}
                  </div>
                  <div className="flex flex-wrap items-center gap-2">
                    <Button onClick={() => void saveQuota()}>保存配额</Button>
                    <Button variant="outline"
                      onClick={() => run(() => adminApi.resetQuotaCounters(quotaUserId as string), "已重置该用户配额计数")}>
                      重置本用户计数
                    </Button>
                    <Button variant="ghost" onClick={() => setQuotaUserId(null)}>关闭</Button>
                  </div>
                  <div className="text-xs text-muted-foreground">留空保存 = 恢复系统默认；0 = 不启用该上限。重置计数不含全局计数与 usage_ledger，写 quota.reset_counters 审计。</div>
                </>
              )}
            </CardContent>
          </Card>
        )}

        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2 text-base"><Ticket className="h-4 w-4" /> 邀请码</CardTitle>
          </CardHeader>
          <CardContent className="space-y-4">
            <div className="flex flex-wrap items-end gap-2">
              <div className="min-w-[220px] flex-1">
                <div className="mb-1 text-xs text-muted-foreground">绑定邮箱（可选）</div>
                <Input placeholder="friend@example.com" value={invEmail} onChange={(e) => setInvEmail(e.target.value)} />
              </div>
              <div>
                <div className="mb-1 text-xs text-muted-foreground">有效小时</div>
                <Input className="w-24" type="number" min={1} max={720} value={invHours} onChange={(e) => setInvHours(e.target.value)} />
              </div>
              <div>
                <div className="mb-1 text-xs text-muted-foreground">可使用次数</div>
                <Input className="w-24" type="number" min={1} max={100} value={invUses} onChange={(e) => setInvUses(e.target.value)} />
              </div>
              <Button onClick={() => void createInvite()}>创建邀请码</Button>
            </div>
            {createdCode && (
              <div className="rounded-md border border-emerald-500/40 bg-emerald-500/10 p-3">
                <div className="text-xs text-muted-foreground">明文邀请码（只显示这一次）</div>
                <code className="mt-1 block break-all text-sm font-semibold">{createdCode}</code>
                <Button className="mt-2" size="sm" variant="outline"
                  onClick={() => { void navigator.clipboard?.writeText(createdCode); setMessage("邀请码已复制") }}>复制</Button>
              </div>
            )}
            <div className="overflow-auto">
              <table className="w-full text-left text-sm">
                <thead className="text-xs text-muted-foreground">
                  <tr className="border-b">
                    <th className="py-2 pr-3">邮箱</th>
                    <th className="py-2 pr-3">已用 / 上限</th>
                    <th className="py-2 pr-3">过期时间</th>
                    <th className="py-2 pr-3">状态</th>
                    <th className="py-2">操作</th>
                  </tr>
                </thead>
                <tbody>
                  {invites.map((inv) => (
                    <tr key={inv.id} className="border-b last:border-0">
                      <td className="py-2 pr-3">{inv.email || <span className="text-muted-foreground">不限邮箱</span>}</td>
                      <td className="py-2 pr-3">{inv.used_count} / {inv.max_uses}</td>
                      <td className="py-2 pr-3 whitespace-nowrap text-xs text-muted-foreground">{fmtDate(inv.expires_at)}</td>
                      <td className="py-2 pr-3">
                        {inv.revoked_at ? <Badge variant="destructive">已撤销</Badge> : <Badge variant={inv.used_count >= inv.max_uses ? "secondary" : "success"}>{inv.used_count >= inv.max_uses ? "已用完" : "可用"}</Badge>}
                      </td>
                      <td className="py-2">
                        {!inv.revoked_at && inv.used_count < inv.max_uses && (
                          <Button size="sm" variant="outline"
                            onClick={() => run(() => adminApi.revokeInvite(inv.id), "邀请码已撤销")}>撤销</Button>
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
              {!invitesQ.isLoading && invites.length === 0 && <div className="py-3 text-sm text-muted-foreground">还没有邀请码</div>}
            </div>
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle className="text-base">最近审计</CardTitle>
          </CardHeader>
          <CardContent>
            {auditQ.isError && <div className="text-sm text-destructive">加载失败：{errText(auditQ.error)}</div>}
            <div className="space-y-1.5">
              {(auditQ.data ?? []).slice(0, 20).map((a) => (
                <div key={a.id} className="flex flex-wrap items-center gap-2 rounded-md border px-3 py-1.5 text-xs">
                  <Badge variant="outline">{a.action}</Badge>
                  <span className="text-muted-foreground">{fmtDate(a.created_at)}</span>
                  <span className="text-muted-foreground">actor {a.actor_user_id.slice(0, 8)}… → {a.target_type || "-"} {a.target_id ? a.target_id.slice(0, 8) + "…" : ""}</span>
                </div>
              ))}
              {!auditQ.isLoading && (auditQ.data ?? []).length === 0 && <div className="text-sm text-muted-foreground">暂无审计记录</div>}
            </div>
          </CardContent>
        </Card>
      </div>
    </div>
  )
}
