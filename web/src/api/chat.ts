import { t } from "@/lib/i18n"
import { client } from "./client"
import { createSseParser } from "./sse"

export interface Conversation {
  id: string
  title: string
  messages: number
  updated_at: string
}

export interface Message {
  role: string
  content: string
  created_at: string
  // WP-05: assistant回答元数据(历史恢复引用卡片/来源徽章)
  metadata?: {
    source?: string
    grounded?: boolean
    retry_count?: number
    citations?: Citation[]
  } | null
}

export interface Citation {
  chunk_id: string
  document_id: string
  page: number
  preview?: string
  score?: number
}

export interface StreamDone {
  answer: string
  citations: Citation[]
  grounded: boolean
  retry_count: number
  conversation_id: string
  source: string
}

export interface StepEvent {
  node: string
  title: string
  detail: string
}
export interface ThoughtEvent {
  tag: string
  call_id?: string | null
  query?: string
  found?: number
  snippets?: { preview: string; score: number; source: string }[]
  name?: string
  args?: Record<string, unknown>
  result?: string
  steps?: { type: string; [k: string]: unknown }[]
  step_type?: string
  arg?: string
}

export const chatApi = {
  conversations: () => client.get<Conversation[]>("/conversations").then((r) => r.data),
  messages: (id: string) => client.get<Message[]>(`/conversations/${id}/messages`).then((r) => r.data),
  removeConversation: (id: string) => client.delete(`/conversations/${id}`).then((r) => r.data),
}

/** SSE 流式问答: step(节点中间结果) + thought(Agent检索推理) + token(生成逐字) 回调 + done.
 *  WP-05: error事件→Promise拒绝(前端按错误收尾; 基线error事件会被静默忽略导致挂起等待). */
export async function streamQuery(
  body: { question: string; conversation_id?: string; kb_ids?: string[]; mode?: string;
          regenerate?: boolean },  // FIX-07: 重新生成(后端不重复存user, 替换末条assistant)
  onStep: (s: StepEvent) => void,
  onThought: (t: ThoughtEvent) => void,
  onToken: (tok: string) => void,
  signal?: AbortSignal
): Promise<StreamDone> {
  const token = localStorage.getItem("token")
  const resp = await fetch("/api/v1/query/stream", {
    method: "POST",
    headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
    body: JSON.stringify(body),
    signal,
  })
  if (!resp.ok) throw new Error(`HTTP ${resp.status}`)
  const reader = resp.body!.getReader()
  const decoder = new TextDecoder()
  let done: StreamDone | null = null
  let streamError: string | null = null
  const parser = createSseParser({
    onEvent: (evt, data) => {
      try {
        if (evt === "step") onStep(JSON.parse(data))
        else if (evt === "thought") onThought(JSON.parse(data))
        else if (evt === "token") onToken(JSON.parse(data).text)
        else if (evt === "done") done = JSON.parse(data)
        else if (evt === "error") streamError = (JSON.parse(data).message as string) || t('api.streamError')
      } catch {
        /* ignore parse error */
      }
    },
  })
  for (;;) {
    const { value, done: rdone } = await reader.read()
    if (rdone) break
    parser.feed(decoder.decode(value, { stream: true }))
  }
  if (streamError && !done) throw new Error(streamError) // 服务端error事件(如超时收尾)→按错误收尾
  if (!done) {
    if (signal?.aborted) throw new DOMException("Aborted", "AbortError") // 用户主动停止, 非异常
    throw new Error(t('api.noDoneEvent'))
  }
  return done
}
