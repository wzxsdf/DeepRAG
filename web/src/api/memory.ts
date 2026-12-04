// 记忆管理 API — 长期记忆(Qdrant agent_memory) + 用户画像facts(MySQL user_facts)
// 全部走axios client(带鉴权拦截器); 后端已收紧为"仅本人"(user_id由JWT推导)

import { client } from "./client"

export type MemoryType = "episodic" | "semantic" | "procedural"

// list_all返回字段(不含source/valid_until)
export interface MemoryItem {
  id: string
  content: string
  memory_type: string
  created_at: string | null
  last_accessed: string | null
  access_count: number
  importance: number
}

export interface MemoryListResp {
  skipped?: boolean
  reason?: string
  user_id?: string
  count?: number
  memories?: MemoryItem[]
}

export interface FactItem {
  fact_key: string
  fact_value: string
  confidence: number
  updated_at: string
}

export interface FactsResp {
  skipped?: boolean
  reason?: string
  user_id?: string
  count?: number
  facts?: FactItem[]
}

// consolidate/status的consolidator对象
export interface ConsolidatorStatus {
  running: boolean
  last_run_at: string | null
  last_stats: Record<string, number>
  run_count: number
  last_error: string | null
}

export const memoryApi = {
  list: (memoryType?: MemoryType) =>
    client.get<MemoryListResp>("/memory/list", { params: memoryType ? { memory_type: memoryType } : {} }).then((r) => r.data),

  update: (memoryId: string, data: { content?: string; importance?: number }) =>
    client.post<{ status: string; memory_id?: string; reason?: string }>("/memory/update", {
      memory_id: memoryId,
      ...data,
    }).then((r) => r.data),

  remove: (memoryId: string) =>
    client.delete<{ status: string; deleted?: string; reason?: string }>(`/memory/${memoryId}`).then((r) => r.data),

  consolidate: () =>
    client.post<{ status: string; skipped?: boolean; reason?: string; stats?: Record<string, number> }>(
      "/memory/consolidate"
    ).then((r) => r.data),

  consolidateStatus: () =>
    client.get<{ status?: string; skipped?: boolean; reason?: string; consolidator?: ConsolidatorStatus }>(
      "/memory/consolidate/status"
    ).then((r) => r.data),

  // 用户画像 facts
  facts: () => client.get<FactsResp>("/memory/facts").then((r) => r.data),

  upsertFact: (key: string, value: string) =>
    client.post<{ status: string; key?: string; reason?: string }>("/memory/facts", { key, value }).then((r) => r.data),

  removeFact: (key: string) =>
    client.delete<{ status: string; deleted?: string }>(`/memory/facts/${encodeURIComponent(key)}`).then((r) => r.data),
}
