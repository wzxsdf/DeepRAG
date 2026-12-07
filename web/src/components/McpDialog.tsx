import { formatDateTime, t, useLang } from "@/lib/i18n"
// MCP 接入面板(20261206) — 生成长效接入令牌 + 按部署方式给出可一键复制的客户端配置
// 背景: v0.3.0 只能在文档里让用户"从 localStorage 抠登录 token", 而登录 JWT 24h 过期, 第二天必 auth_error;
// 且宿主机进程连 Docker 全栈时读不到容器卷里的父块(静默降级) → Docker 用户走"容器内运行 MCP"
import { useEffect, useState } from "react"
import { useQuery } from "@tanstack/react-query"
import { Check, Copy, RefreshCw } from "lucide-react"
import { authApi } from "@/api/auth"
import { Button } from "@/components/ui/button"
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { cn } from "@/lib/utils"

// 发版时同步: 免 clone 安装命令固定的 git tag(可复现, 不随 main 漂移)
const INSTALL_REF = "v0.3.1"
const ENV_FILE_PLACEHOLDER = "/path/to/DeepRAG/.env"
const COMPOSE_PLACEHOLDER = "/path/to/DeepRAG/docker-compose.full.yml"

function hostConfig(token: string): string {
  return JSON.stringify(
    {
      mcpServers: {
        deeprag: {
          command: "deeprag-mcp",
          env: { DEEPRAG_ENV_FILE: ENV_FILE_PLACEHOLDER, DEEPRAG_MCP_TOKEN: token },
        },
      },
    },
    null,
    2
  )
}

// 容器内运行: 复用 api 服务的 env_file/对象存储卷(与后端同口径), 宿主机零 Python; 令牌经 -e 从客户端环境透传
function dockerConfig(token: string): string {
  return JSON.stringify(
    {
      mcpServers: {
        deeprag: {
          command: "docker",
          args: [
            "compose", "-f", COMPOSE_PLACEHOLDER,
            "run", "--rm", "-T", "--no-deps", "-e", "DEEPRAG_MCP_TOKEN", "api", "deeprag-mcp",
          ],
          env: { DEEPRAG_MCP_TOKEN: token },
        },
      },
    },
    null,
    2
  )
}

function CodeBlock({ label, code }: { label?: string; code: string }) {
  const [copied, setCopied] = useState(false)
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(code)
      setCopied(true)
      setTimeout(() => setCopied(false), 1500)
    } catch {
      // 剪贴板不可用(非安全上下文): 保持可选中, 用户手动复制
    }
  }
  return (
    <div>
      <div className="mb-1 flex items-center justify-between">
        <span className="text-xs font-medium text-muted-foreground">{label}</span>
        <button
          onClick={copy}
          className="flex items-center gap-1 rounded px-1.5 py-0.5 text-xs text-muted-foreground transition-colors hover:bg-accent hover:text-foreground"
          title={t('common.copy')}
        >
          {copied ? <Check className="h-3.5 w-3.5 text-green-600" /> : <Copy className="h-3.5 w-3.5" />}
          {copied ? t('common.copied') : t('common.copy')}
        </button>
      </div>
      {/* pre-wrap+break-all: 长令牌行在弹窗内换行。原 whitespace-pre 不换行, 而弹窗是grid、子项min-width:auto,
          一行259字符的令牌把内容撑到1937px宽(弹窗仅672px), 一点右侧按钮就横向滚到尽头只剩空白(浏览器实测) */}
      <pre className="overflow-x-auto whitespace-pre-wrap break-all rounded-md border bg-muted/50 p-3 text-xs leading-relaxed">{code}</pre>
    </div>
  )
}

export function McpDialog({ open, onOpenChange }: { open: boolean; onOpenChange: (o: boolean) => void }) {
  useLang();
  const [token, setToken] = useState<string | null>(null)
  const [expiresAt, setExpiresAt] = useState<string | null>(null)
  const [mode, setMode] = useState<"docker" | "host">("docker")
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const status = useQuery({
    queryKey: ["mcp-token-status"],
    queryFn: authApi.mcpTokenStatus,
    enabled: open,
    refetchOnWindowFocus: false,
  })

  // 关闭即清: 令牌只显示这一次(后端只存指纹, 之后无法再取回)
  useEffect(() => {
    if (!open) {
      setToken(null)
      setExpiresAt(null)
      setError(null)
    }
  }, [open])

  const generate = async () => {
    setBusy(true)
    setError(null)
    try {
      const r = await authApi.mcpTokenCreate()
      setToken(r.token)
      setExpiresAt(r.expires_at)
      await status.refetch()
    } catch (e) {
      const detail = (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail
      setError(detail || t('mcp.generateFailed'))
    } finally {
      setBusy(false)
    }
  }

  const activeUntil = token ? expiresAt : status.data?.active ? status.data.expires_at : null

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-2xl">
        <DialogHeader className="min-w-0">
          <DialogTitle>{t('mcp.title')}</DialogTitle>
          <DialogDescription>{t('mcp.intro')}</DialogDescription>
        </DialogHeader>

        {/* 第 1 步: 接入令牌 (min-w-0: grid子项允许收缩, 不被内部宽内容撑开) */}
        <div className="min-w-0 rounded-lg border p-3">
          <div className="mb-2 text-sm font-medium">{t('mcp.tokenSection')}</div>
          {token ? (
            <div className="space-y-2">
              <code className="block break-all rounded-md bg-muted/50 px-2 py-1.5 text-xs">{token}</code>
              <p className="text-xs text-amber-600 dark:text-amber-400">
                {t('mcp.tokenExpiry', { until: activeUntil ? formatDateTime(activeUntil) : "-" })}
              </p>
            </div>
          ) : (
            <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
              <p className="text-xs text-muted-foreground">
                {status.data?.active
                  ? t('mcp.tokenExisting', {
                      until: status.data.expires_at ? formatDateTime(status.data.expires_at) : "-",
                    })
                  : t('mcp.noToken')}
              </p>
            </div>
          )}
          {error && <p className="mt-2 text-xs text-red-500">{error}</p>}
          {!token && (
            <Button size="sm" variant="outline" className="mt-2" onClick={generate} disabled={busy}>
              <RefreshCw className={cn("h-4 w-4", busy && "animate-spin")} />
              {busy ? t('common.generating') : status.data?.active ? t('mcp.regenerate') : t('mcp.generate')}
            </Button>
          )}
        </div>

        {/* 第 2 步: 客户端配置 */}
        <div className="min-w-0 rounded-lg border p-3">
          <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
            <div className="text-sm font-medium">{t('mcp.configSection')}</div>
            <div className="flex rounded-md border p-0.5 text-xs">
              {(
                [
                  ["docker", t('mcp.docker')],
                  ["host", t('mcp.host')],
                ] as const
              ).map(([m, label]) => (
                <button
                  key={m}
                  onClick={() => setMode(m)}
                  className={cn(
                    "rounded px-2 py-1 transition-colors",
                    mode === m ? "bg-primary/10 font-medium text-primary" : "text-muted-foreground hover:text-foreground"
                  )}
                >
                  {label}
                </button>
              ))}
            </div>
          </div>

          <div className="space-y-3">
            {mode === "docker" ? (
              <>
                <p className="text-xs text-muted-foreground">{t('mcp.dockerIntro')}</p>
                <CodeBlock code={dockerConfig(token ?? t('mcp.tokenPlaceholder'))} />
              </>
            ) : (
              <>
                <p className="text-xs text-muted-foreground">{t('mcp.hostIntro')}</p>
                <CodeBlock
                  label={t('mcp.installEither')}
                  code={`uv tool install "deeprag[mcp] @ git+https://github.com/wzxsdf/DeepRAG@${INSTALL_REF}"\n${t('mcp.hostInstallComment')}`}
                />
                <CodeBlock code={hostConfig(token ?? t('mcp.tokenPlaceholder'))} />
                <p className="text-xs text-muted-foreground">{t('mcp.hostWarning')}</p>
              </>
            )}
          </div>
        </div>

        <ul className="min-w-0 list-disc space-y-1 pl-5 text-xs text-muted-foreground">
          <li>{t('mcp.note1')}</li>
          <li>{t('mcp.note2')}</li>
          <li>{t('mcp.note3')}</li>
        </ul>
      </DialogContent>
    </Dialog>
  )
}
