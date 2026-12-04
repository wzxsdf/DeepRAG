import axios from "axios"

export const client = axios.create({ baseURL: "/api/v1", timeout: 300000 })

client.interceptors.request.use((config) => {
  const token = localStorage.getItem("token")
  if (token) config.headers.Authorization = `Bearer ${token}`
  return config
})

client.interceptors.response.use(
  (r) => r,
  (err) => {
    if (err.response?.status === 401) {
      // token收口: 裸token(authz用)与deeprag-auth副本(zustand persist)同清, 防ProtectedRoute读到残留误判已登录
      localStorage.removeItem("token")
      localStorage.removeItem("deeprag-auth")
      if (!location.pathname.startsWith("/login")) location.href = "/login"
    }
    return Promise.reject(err)
  }
)
