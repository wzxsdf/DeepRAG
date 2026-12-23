import { client } from "./client"

export interface KbItem {
  id: string
  name: string
  doc_count: number
  created_at: string
  // WP-01: 公共库只读(owner_id=NULL), 私有库仅owner可写; 前端据此隐藏写控件(安全边界在后端)
  can_write: boolean
}

export const kbApi = {
  list: () => client.get<KbItem[]>("/kbs").then((r) => r.data),
  create: (name: string) => client.post<{ id: string; name: string }>("/kbs", { name }).then((r) => r.data),
  rename: (id: string, name: string) => client.patch<{ id: string; name: string }>(`/kbs/${id}`, { name }).then((r) => r.data),
  remove: (id: string) => client.delete(`/kbs/${id}`).then((r) => r.data),
}
