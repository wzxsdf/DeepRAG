// 路由表 - 页面懒加载(登录页不再加载recharts/语法高亮等重组件); RootLayout/ProtectedRoute轻量保持静态

import { lazy, Suspense } from "react"
import { BrowserRouter, Routes, Route, Navigate } from "react-router-dom"
import { Loader2 } from "lucide-react"
import { RootLayout } from "@/components/layout/RootLayout"
import { ProtectedRoute } from "@/components/layout/ProtectedRoute"

const Login = lazy(() => import("@/pages/Login"))
const Register = lazy(() => import("@/pages/Register"))
const Chat = lazy(() => import("@/pages/Chat"))
const KnowledgeBase = lazy(() => import("@/pages/KnowledgeBase"))
const Monitor = lazy(() => import("@/pages/Monitor"))
const Memory = lazy(() => import("@/pages/Memory"))
const Admin = lazy(() => import("@/pages/Admin"))

function PageFallback() {
  return (
    <div className="flex h-dvh items-center justify-center bg-background">
      <Loader2 className="h-6 w-6 animate-spin text-primary" />
    </div>
  )
}

export default function App() {
  return (
    <BrowserRouter>
      <Suspense fallback={<PageFallback />}>
        <Routes>
          <Route path="/login" element={<Login />} />
          <Route path="/register" element={<Register />} />
          <Route
            element={
              <ProtectedRoute>
                <RootLayout />
              </ProtectedRoute>
            }
          >
            <Route path="/chat" element={<Chat />} />
            <Route path="/kb" element={<KnowledgeBase />} />
            <Route path="/monitor" element={<Monitor />} />
            <Route path="/memory" element={<Memory />} />
            <Route path="/admin" element={<Admin />} />
          </Route>
          <Route path="*" element={<Navigate to="/chat" replace />} />
        </Routes>
      </Suspense>
    </BrowserRouter>
  )
}
