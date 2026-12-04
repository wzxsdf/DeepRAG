import { client } from "./client"

export interface Metrics {
  jobs: Record<string, number>
  documents: number
  chunks: number
  conversations: number
  messages: number
  dependencies: Record<string, string>
  // 各store未启用则字段缺省; 空对象=长期记忆整体未开启
  memory?: {
    agent_memory_total?: number
    user_facts_total?: number
    queue_pending?: number
  }
}

export const monitorApi = {
  metrics: () => client.get<Metrics>("/metrics").then((r) => r.data),
}
