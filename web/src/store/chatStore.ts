import { t } from "@/lib/i18n"
// 聊天状态管理 - Zustand store

import { create } from 'zustand';
import { devtools } from 'zustand/middleware';
import { chatApi, type Citation } from '@/api/chat';

// 后端工具调用事件的固定占位 result(协议值, 不是界面文案).
const RUNNING_RESULT = '\u6267\u884c\u4e2d'; // backend protocol placeholder, not UI copy

// 检索片段(后端thought:tag=retrieval事件的snippets)
export interface TraceSnippet {
  preview: string;
  score: number;
  source: string;
}

// Agent执行轨迹条目(实时展示后端状态: 节点进度/检索明细/工具调用/规划)
export interface TraceItem {
  id: string;
  kind: 'step' | 'tool' | 'plan' | 'plan_exec' | 'retrieval';
  ts: number;
  // step
  node?: string;
  title?: string;
  detail?: string;
  // tool_call
  name?: string;
  args?: Record<string, unknown>;
  result?: string;
  callId?: string;
  // plan / plan_exec
  steps?: { type: string; query?: string; city?: string; expression?: string }[];
  stepType?: string;
  arg?: string;
  // retrieval
  query?: string;
  found?: number;
  snippets?: TraceSnippet[];
}

// 消息类型
export interface ChatMessage {
  id: string;
  role: 'user' | 'assistant';
  content: string;
  timestamp: Date;
  sources?: SourceInfo[];
  isStreaming?: boolean;
  error?: string;
  trace?: TraceItem[];
  mode?: string;        // WP-05: 发送时的模式(重试/重新生成保持原模式)
  stopped?: boolean;    // WP-05: 用户停止生成的部分回答 — 未入服务端历史(UI明示, 不与历史混淆)
  // done事件回填的最终元数据
  source?: string;      // kb_grounded/non_kb/tool/planned/fallback_unverified/refused
  grounded?: boolean;
  retryCount?: number;
  citationCount?: number;
  citations?: Citation[]; // 引用溯源(chunk_id/document_id/page/preview/score)
}

// 源码信息
export interface SourceInfo {
  id: string;
  content: string;
  score?: number;
  metadata?: Record<string, any>;
}

// 会话信息
export interface ConversationSession {
  id: string;
  title: string;
  createdAt: Date;
  lastActivity: Date;
  messageCount: number;
}

// 聊天状态接口
interface ChatState {
  // 当前消息
  messages: ChatMessage[];

  // 当前输入
  currentInput: string;

  // 会话管理
  currentSessionId: string | null;
  sessions: ConversationSession[];

  // UI状态
  isLoading: boolean;
  isStreaming: boolean;
  error: string | null;

  // 设置
  maxHistory: number;

  // WP-05: 请求世代守卫 — 切换会话/新对话/登出使旧流的迟到事件失效
  requestEpoch: number;
  activeAbort: AbortController | null;

  // Actions
  setCurrentInput: (input: string) => void;
  addMessage: (message: Omit<ChatMessage, 'id' | 'timestamp'>) => string;
  updateMessage: (id: string, updates: Partial<ChatMessage>) => void;
  removeMessage: (id: string) => void;
  clearMessages: () => void;

  setLoading: (loading: boolean) => void;
  setStreaming: (streaming: boolean) => void;
  setError: (error: string | null) => void;

  registerAbort: (controller: AbortController | null) => void;
  abortActive: () => void;          // 中止活动流 + epoch自增(迟到事件失效)
  currentEpoch: () => number;

  setCurrentSession: (sessionId: string | null) => void;
  newChat: () => void;
  appendToMessage: (id: string, text: string) => void;
  appendTrace: (messageId: string, item: Omit<TraceItem, 'id' | 'ts'>) => void;
  patchRunningTool: (messageId: string, callId: string | undefined, name: string, result: string) => void;
  loadSessions: () => Promise<void>;
  loadConversation: (id: string) => Promise<boolean>; // 切换历史会话(拉消息回填), 失败返回false
  removeSession: (id: string) => Promise<boolean>;    // 删除会话(后端+列表), 删当前会话则清空聊天区
  resetForLogout: () => void;                        // WP-05: 登出/换号集中清理(流/消息/本地会话指针)

  // 重置
  reset: () => void;
}

// 创建聊天store
export const useChatStore = create<ChatState>()(
  devtools(
    (set, get) => ({
      // 初始状态
      messages: [],
      currentInput: '',
      currentSessionId: null,
      sessions: [],
      isLoading: false,
      isStreaming: false,
      error: null,
      maxHistory: 50,
      requestEpoch: 0,
      activeAbort: null,

      // WP-05: 活动流注册/中止 — 新对话/切会话/登出时abort并使迟到事件失效
      registerAbort: (controller) => {
        set({ activeAbort: controller });
      },
      abortActive: () => {
        const c = get().activeAbort;
        if (c) c.abort();
        set((state) => ({ requestEpoch: state.requestEpoch + 1, activeAbort: null,
                          isLoading: false, isStreaming: false }));
      },
      currentEpoch: () => get().requestEpoch,

      // 设置当前输入
      setCurrentInput: (input: string) => {
        set({ currentInput: input });
      },

      // 添加消息
      addMessage: (message) => {
        const id = `msg-${Date.now()}-${Math.random().toString(36).substr(2, 9)}`;
        const newMessage: ChatMessage = {
          id,
          isStreaming: message.role === 'assistant',
          ...message,
          timestamp: new Date()
        };

        set((state) => ({
          messages: [...state.messages, newMessage]
        }));

        return id;
      },

      // 更新消息
      updateMessage: (id, updates) => {
        set((state) => ({
          messages: state.messages.map(msg =>
            msg.id === id ? { ...msg, ...updates } : msg
          )
        }));
      },

      // 删除消息
      removeMessage: (id) => {
        set((state) => ({
          messages: state.messages.filter(msg => msg.id !== id)
        }));
      },

      // 清空消息
      clearMessages: () => {
        set({ messages: [] });
      },

      // 设置加载状态
      setLoading: (loading) => {
        set({ isLoading: loading });
      },

      // 设置流式状态
      setStreaming: (streaming) => {
        set({ isStreaming: streaming });
      },

      // 设置错误
      setError: (error) => {
        set({ error });
      },

      // 设置当前会话(localStorage持久化, 刷新后由ChatInterface恢复)
      setCurrentSession: (sessionId) => {
        set({ currentSessionId: sessionId });
        if (sessionId) localStorage.setItem('chat-current-session', sessionId);
        else localStorage.removeItem('chat-current-session');
      },

      // 开启新对话(清空消息; conversation_id留空, 首条消息后由后端done事件返回真实id)
      // WP-05: 流式中新建对话必须先abort活动流并使迟到事件失效, 旧session不得写回
      newChat: () => {
        get().abortActive();
        localStorage.removeItem('chat-current-session');
        set({ messages: [], currentSessionId: null, error: null });
      },

      // 追加token到指定消息(流式生成)
      appendToMessage: (id, text) => {
        set((state) => ({
          messages: state.messages.map(msg =>
            msg.id === id ? { ...msg, content: (msg.content || '') + text } : msg
          )
        }));
      },

      // 追加执行轨迹条目(Agent节点进度/检索/工具/规划)
      appendTrace: (messageId, item) => {
        set((state) => ({
          messages: state.messages.map(msg =>
            msg.id === messageId
              ? { ...msg, trace: [...(msg.trace || []), { ...item, id: `tr-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`, ts: Date.now() }] }
              : msg
          )
        }));
      },

      // 工具执行完成: 按 callId(优先)或同名回填结果到running条目
      patchRunningTool: (messageId, callId, name, result) => {
        set((state) => ({
          messages: state.messages.map(msg => {
            if (msg.id !== messageId) return msg;
            const trace = (msg.trace || []).map(it => {
              const match = callId
                ? it.kind === 'tool' && it.callId === callId
                : it.kind === 'tool' && it.name === name && it.result === RUNNING_RESULT;
              return match ? { ...it, result, callId: it.callId ?? callId } : it;
            });
            return { ...msg, trace };
          })
        }));
      },

      // 加载会话列表(后端契约: GET /conversations → [{id,title,messages,updated_at}]; 走axios获得401拦截)
      loadSessions: async () => {
        try {
          const data = await chatApi.conversations();
          const sessions: ConversationSession[] = (Array.isArray(data) ? data : []).map((c: any) => ({
            id: c.id,
            title: c.title || t('sidebar.newChat'),
            createdAt: new Date(c.updated_at),
            lastActivity: new Date(c.updated_at),
            messageCount: c.messages ?? 0
          }));
          set({ sessions });
        } catch (error) {
          console.error(t('store.loadListFailed'), error);
        }
      },

  // 加载某会话历史消息回填聊天区(后端契约: GET /conversations/{id}/messages → [{role,content,created_at,metadata}])
  // WP-05: 切会话先abort活动流(旧流事件失效); metadata回填source/grounded/citations — 刷新后引用可恢复
  loadConversation: async (id) => {
    get().abortActive();
    // FIX-07: 异步历史加载带epoch守卫 — await前后校验请求代次;
    // 用户在等待期间发送/切换/新对话/登出后, 迟到的历史响应完全丢弃(不再覆盖新消息/回绑旧session)
    const epoch = get().requestEpoch;
    try {
      const msgs = await chatApi.messages(id);
      if (get().requestEpoch !== epoch) {
        return false; // 代次已推进: 本次历史响应作废
      }
      const messages: ChatMessage[] = msgs.map((m: any, i: number) => {
        const meta = m.metadata || {};
        return {
          id: `hist-${id}-${i}`,
          role: m.role === 'user' ? 'user' : 'assistant',
          content: m.content,
          timestamp: new Date(m.created_at),
          sources: [],
          // FIX-07: 恢复原mode(user消息metadata记录发送时模式) — 重试不再一律回退kb
          ...(m.role === 'user' && meta.mode ? { mode: meta.mode as string } : {}),
          source: meta.source,
          grounded: meta.grounded,
          retryCount: meta.retry_count,
          citationCount: Array.isArray(meta.citations) ? meta.citations.length : 0,
          citations: Array.isArray(meta.citations) ? meta.citations : [],
        };
      });
      if (get().requestEpoch !== epoch) {
        return false; // 双重校验: set前再查一次(await后到set之间的同步间隙也覆盖)
      }
      set({ messages, currentSessionId: id, error: null });
      localStorage.setItem('chat-current-session', id);
      return true;
    } catch (error) {
      console.error(t('store.loadMessagesFailed'), error);
      return false;
    }
  },

      // 删除会话(后端按归属删消息 + 本地列表移除); 删的是当前会话则清空聊天区
      removeSession: async (id) => {
        try {
          await chatApi.removeConversation(id);
        } catch (error) {
          console.error(t('store.deleteFailed'), error);
          return false;
        }
        const wasCurrent = get().currentSessionId === id;
        set((state) => ({
          sessions: state.sessions.filter((s) => s.id !== id),
          ...(wasCurrent ? { messages: [], currentSessionId: null } : {})
        }));
        if (wasCurrent) localStorage.removeItem('chat-current-session');
        return true;
      },

      // WP-05: 登出/换号集中清理 — abort活动流+清消息+清本地会话指针, 重登另一账号不看到前一个人的聊天状态
      resetForLogout: () => {
        get().abortActive();
        localStorage.removeItem('chat-current-session');
        set({ messages: [], sessions: [], currentSessionId: null, currentInput: '',
              isLoading: false, isStreaming: false, error: null });
      },

      // 重置状态
      reset: () => {
        set({
          messages: [],
          currentInput: '',
          isLoading: false,
          isStreaming: false,
          error: null
        });
      }
    }),
    {
      name: 'ChatStore'
    }
  )
);