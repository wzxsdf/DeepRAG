import { getLang, setLang, t, useLang } from "@/lib/i18n"
// 全局布局 - 桌面常驻侧栏(nav+历史会话) / 移动端抽屉+顶栏(h-dvh防地址栏遮挡)
// 导航: 对话/知识库/记忆/监控; 会话列表全局可见, 点击跳/chat回填; 底部「MCP 接入」面板(20261206)

import { NavLink, Outlet, useLocation } from "react-router-dom"
import { useEffect, useState } from "react"
import { motion, AnimatePresence } from "framer-motion"
import { MessageSquare, FolderOpen, Activity, LogOut, Sparkles, Brain, Menu, Plug, Languages, Shield } from "lucide-react"
import { Button } from "@/components/ui/button"
import { useAuthStore } from "@/store/authStore"
import { useChatStore } from "@/store/chatStore"
import { SidebarSessions } from "@/components/layout/SidebarSessions"
import { McpDialog } from "@/components/McpDialog"
import { cn } from "@/lib/utils"

const nav = [
  { to: "/chat", labelKey: "nav.chat", icon: MessageSquare },
  { to: "/kb", labelKey: "common.kb", icon: FolderOpen },
  { to: "/memory", labelKey: "nav.memory", icon: Brain },
  { to: "/monitor", labelKey: "nav.monitor", icon: Activity },
] as const

export function RootLayout() {
  useLang()
  const user = useAuthStore((s) => s.user)
  const logout = useAuthStore((s) => s.logout)
  const loadSessions = useChatStore((s) => s.loadSessions)
  const location = useLocation()
  const [drawerOpen, setDrawerOpen] = useState(false)
  const [mcpOpen, setMcpOpen] = useState(false)

  // 会话列表全局拉取(聊天页发送后也会刷新列表)
  useEffect(() => {
    loadSessions()
  }, [loadSessions])

  const closeDrawer = () => setDrawerOpen(false)

  return (
    <div className="flex h-dvh overflow-hidden bg-background">
      {/* 移动端遮罩 */}
      {drawerOpen && (
        <div className="fixed inset-0 z-30 bg-black/50 md:hidden" onClick={closeDrawer} />
      )}

      {/* 侧栏: 移动端抽屉(fixed+translate) / 桌面常驻 */}
      <aside
        className={cn(
          "fixed inset-y-0 left-0 z-40 flex w-60 shrink-0 flex-col border-r bg-card transition-transform duration-200",
          "md:static md:translate-x-0",
          drawerOpen ? "translate-x-0" : "-translate-x-full"
        )}
      >
        <div className="flex items-center gap-2.5 p-5 border-b">
          <div className="flex h-9 w-9 items-center justify-center rounded-lg bg-gradient-to-br from-indigo-500 to-violet-500 shadow-md">
            <Sparkles className="h-5 w-5 text-white" />
          </div>
          <div>
            <div className="font-bold leading-tight">DeepRAG</div>
            <div className="text-xs text-muted-foreground">Agentic RAG</div>
          </div>
        </div>
        <nav className="p-3 pb-1 space-y-1">
          {nav.map((n) => (
            <NavLink
              key={n.to}
              to={n.to}
              onClick={closeDrawer}
              className={({ isActive }) =>
                cn(
                  "flex items-center gap-3 rounded-md px-3 py-2 text-sm font-medium transition-colors",
                  isActive ? "bg-primary/10 text-primary" : "text-muted-foreground hover:bg-accent hover:text-foreground"
                )
              }
            >
              <n.icon className="h-4 w-4" /> {t(n.labelKey)}
            </NavLink>
          ))}
          {user?.role === "admin" && (
            <NavLink
              to="/admin"
              onClick={closeDrawer}
              className={({ isActive }) =>
                cn(
                  "flex items-center gap-3 rounded-md px-3 py-2 text-sm font-medium transition-colors",
                  isActive ? "bg-primary/10 text-primary" : "text-muted-foreground hover:bg-accent hover:text-foreground"
                )
              }
            >
              <Shield className="h-4 w-4" /> {t("nav.admin")}
            </NavLink>
          )}
        </nav>
        {/* 历史会话区: 占据剩余高度, 列表内部滚动; 移动端点击后关抽屉 */}
        <SidebarSessions onNavigate={closeDrawer} />
        <div className="p-3 border-t">
          <div className="px-3 py-1.5 mb-1 text-xs text-muted-foreground truncate">{user?.email}</div>
          <Button
            variant="ghost"
            size="sm"
            className="w-full justify-start text-muted-foreground"
            onClick={() => {
              closeDrawer()
              setMcpOpen(true)
            }}
          >
            <Plug className="h-4 w-4" /> {t('mcp.title')}
          </Button>
          <Button
            variant="ghost"
            size="sm"
            className="w-full justify-start text-muted-foreground"
            onClick={() => setLang(getLang() === "zh" ? "en" : "zh")}
          >
            <Languages className="h-4 w-4" />{" "}
            {t(getLang() === "zh" ? "i18n.switchEnglish" : "i18n.switchChinese")}
          </Button>
          <Button
            variant="ghost"
            size="sm"
            className="w-full justify-start text-muted-foreground"
            onClick={() => {
              // WP-05: 登出集中清理 — abort活动流+清聊天状态与本地会话指针, 换号登录不残留前一个人的会话
              useChatStore.getState().resetForLogout()
              logout()
              window.location.href = "/login"
            }}
          >
            <LogOut className="h-4 w-4" /> {t('nav.signOut')}
          </Button>
        </div>
      </aside>

      {/* 主列: 移动端顶栏(汉堡+logo) + 内容区 */}
      <div className="flex min-w-0 flex-1 flex-col">
        <div className="flex items-center gap-3 border-b border-border bg-card/80 px-3 py-2 backdrop-blur md:hidden">
          <button
            onClick={() => setDrawerOpen(true)}
            className="rounded-md p-1.5 text-muted-foreground transition-colors hover:bg-accent hover:text-foreground"
            title={t('nav.openMenu')}
          >
            <Menu className="h-5 w-5" />
          </button>
          <div className="flex items-center gap-2">
            <div className="flex h-7 w-7 items-center justify-center rounded-md bg-gradient-to-br from-indigo-500 to-violet-500">
              <Sparkles className="h-4 w-4 text-white" />
            </div>
            <span className="font-bold text-foreground">DeepRAG</span>
          </div>
        </div>
        <main className="min-h-0 flex-1 overflow-hidden">
          <AnimatePresence mode="wait">
            <motion.div
              key={location.pathname}
              className="h-full"
              initial={{ opacity: 0, y: 8 }}
              animate={{ opacity: 1, y: 0 }}
              exit={{ opacity: 0, y: -8 }}
              transition={{ duration: 0.2 }}
            >
              <Outlet />
            </motion.div>
          </AnimatePresence>
        </main>
      </div>
      <McpDialog open={mcpOpen} onOpenChange={setMcpOpen} />
    </div>
  )
}
