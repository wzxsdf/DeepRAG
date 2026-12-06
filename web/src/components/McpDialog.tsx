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
          title="复制"
        >
          {copied ? <Check className="h-3.5 w-3.5 text-green-600" /> : <Copy className="h-3.5 w-3.5" />}
          {copied ? "已复制" : "复制"}
        </button>
      </div>
      {/* pre-wrap+break-all: 长令牌行在弹窗内换行。原 whitespace-pre 不换行, 而弹窗是grid、子项min-width:auto,
          一行259字符的令牌把内容撑到1937px宽(弹窗仅672px), 一点右侧按钮就横向滚到尽头只剩空白(浏览器实测) */}
      <pre className="overflow-x-auto whitespace-pre-wrap break-all rounded-md border bg-muted/50 p-3 text-xs leading-relaxed">{code}</pre>
    </div>
  )
}

export function McpDialog({ open, onOpenChange }: { open: boolean; onOpenChange: (o: boolean) => void }) {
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
      setError(detail || "生成失败, 请重试")
    } finally {
      setBusy(false)
    }
  }

  const activeUntil = token ? expiresAt : status.data?.active ? status.data.expires_at : null

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-2xl">
        <DialogHeader className="min-w-0">
          <DialogTitle>MCP 接入</DialogTitle>
          <DialogDescription>
            把你的 DeepRAG 知识库接进 Claude Code / Cursor：kb_list 列知识库、kb_search 检索片段、kb_ask 完整 CRAG 问答
          </DialogDescription>
        </DialogHeader>

        {/* 第 1 步: 接入令牌 (min-w-0: grid子项允许收缩, 不被内部宽内容撑开) */}
        <div className="min-w-0 rounded-lg border p-3">
          <div className="mb-2 text-sm font-medium">1. 接入令牌</div>
          {token ? (
            <div className="space-y-2">
              <code className="block break-all rounded-md bg-muted/50 px-2 py-1.5 text-xs">{token}</code>
              <p className="text-xs text-amber-600 dark:text-amber-400">
                令牌只显示这一次（到期 {activeUntil ? new Date(activeUntil).toLocaleString() : "-"}），已自动填入下方配置。关闭后无法再查看，丢失请重新生成。
              </p>
            </div>
          ) : (
            <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
              <p className="text-xs text-muted-foreground">
                {status.data?.active
                  ? `已有有效令牌（到期 ${status.data.expires_at ? new Date(status.data.expires_at).toLocaleString() : "-"}）。令牌无法再次查看，需要新的请重新生成。`
                  : "还没有接入令牌。"}
              </p>
            </div>
          )}
          {error && <p className="mt-2 text-xs text-red-500">{error}</p>}
          {!token && (
            <Button size="sm" variant="outline" className="mt-2" onClick={generate} disabled={busy}>
              <RefreshCw className={cn("h-4 w-4", busy && "animate-spin")} />
              {busy ? "生成中…" : status.data?.active ? "重新生成（旧令牌立即失效）" : "生成接入令牌"}
            </Button>
          )}
        </div>

        {/* 第 2 步: 客户端配置 */}
        <div className="min-w-0 rounded-lg border p-3">
          <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
            <div className="text-sm font-medium">2. 写入客户端配置</div>
            <div className="flex rounded-md border p-0.5 text-xs">
              {(
                [
                  ["docker", "Docker 全栈部署"],
                  ["host", "宿主机安装"],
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
                <p className="text-xs text-muted-foreground">
                  MCP server 在容器里运行（镜像自带），配置与对象存储沿用 api 服务定义，宿主机不需要 Python。把路径换成你的 docker-compose.full.yml 绝对路径，加进 Claude Code（.mcp.json）或 Cursor 的 mcpServers：
                </p>
                <CodeBlock code={dockerConfig(token ?? "<先生成接入令牌>")} />
              </>
            ) : (
              <>
                <p className="text-xs text-muted-foreground">
                  适合宿主机开发模式（docker compose up -d 起依赖 + 本机跑 API）。先安装，再把下面配置加进客户端，路径换成你的 DeepRAG 仓库里 .env 的绝对路径：
                </p>
                <CodeBlock label="安装（二选一）" code={`uv tool install "deeprag[mcp] @ git+https://github.com/wzxsdf/DeepRAG@${INSTALL_REF}"\n# 或在仓库目录: pip install -e ".[mcp]"`} />
                <CodeBlock code={hostConfig(token ?? "<先生成接入令牌>")} />
                <p className="text-xs text-muted-foreground">
                  注意：知识库是 Docker 全栈部署的请不要用这种方式——文档对象在容器卷里，宿主机进程读不到父块上下文，答案质量会下降但不报错。
                </p>
              </>
            )}
          </div>
        </div>

        <ul className="min-w-0 list-disc space-y-1 pl-5 text-xs text-muted-foreground">
          <li>接入令牌只能通过 MCP 检索知识库，不能调用 REST API；重新生成会让旧令牌立即失效。</li>
          <li>检索范围与网页端一致：公共知识库 + 你自己的私有知识库。</li>
          <li>kb_ask 是完整 CRAG 链路，一般 8~30 秒（取决于 LLM 端点），客户端的工具超时建议设到 120 秒以上。</li>
        </ul>
      </DialogContent>
    </Dialog>
  )
}
