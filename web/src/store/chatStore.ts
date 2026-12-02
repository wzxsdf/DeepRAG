// 聊天状态管理 - Zustand store

import { create } from 'zustand';
import { devtools } from 'zustand/middleware';
import { chatApi, type Citation } from '@/api/chat';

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

  // Actions
  setCurrentInput: (input: string) => void;
  addMessage: (message: Omit<ChatMessage, 'id' | 'timestamp'>) => string;
  updateMessage: (id: string, updates: Partial<ChatMessage>) => void;
  removeMessage: (id: string) => void;
  clearMessages: () => void;

  setLoading: (loading: boolean) => void;
  setStreaming: (streaming: boolean) => void;
  setError: (error: string | null) => void;

  setCurrentSession: (sessionId: string | null) => void;
  newChat: () => void;
  appendToMessage: (id: string, text: string) => void;
  appendTrace: (messageId: string, item: Omit<TraceItem, 'id' | 'ts'>) => void;
  patchRunningTool: (messageId: string, callId: string | undefined, name: string, result: string) => void;
  loadSessions: () => Promise<void>;
  loadConversation: (id: string) => Promise<boolean>; // 切换历史会话(拉消息回填), 失败返回false
  removeSession: (id: string) => Promise<boolean>;    // 删除会话(后端+列表), 删当前会话则清空聊天区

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
      newChat: () => {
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
                : it.kind === 'tool' && it.name === name && it.result === '(执行中)';
              return match ? { ...it, result, callId: it.callId ?? callId } : it;
            });
            return { ...msg, trace };
          })
        }));
      },

      // 加载会话列表(后端契约: GET /api/v1/conversations → [{id,title,messages,updated_at}], 需Bearer)
      loadSessions: async () => {
        try {
          const token = localStorage.getItem('token');
          const response = await fetch('/api/v1/conversations', {
            headers: {
              'Content-Type': 'application/json',
              ...(token ? { Authorization: `Bearer ${token}` } : {})
            }
          });

          if (response.ok) {
            const data = await response.json();
            const sessions: ConversationSession[] = (Array.isArray(data) ? data : []).map((c: any) => ({
              id: c.id,
              title: c.title || '新对话',
              createdAt: new Date(c.updated_at),
              lastActivity: new Date(c.updated_at),
              messageCount: c.messages ?? 0
            }));
            set({ sessions });
          }
        } catch (error) {
          console.error('加载会话列表失败:', error);
        }
      },

      // 加载某会话历史消息回填聊天区(后端契约: GET /conversations/{id}/messages → [{role,content,created_at}])
      loadConversation: async (id) => {
        try {
          const msgs = await chatApi.messages(id);
          const messages: ChatMessage[] = msgs.map((m, i) => ({
            id: `hist-${id}-${i}`,
            role: m.role === 'user' ? 'user' : 'assistant',
            content: m.content,
            timestamp: new Date(m.created_at),
            sources: []
          }));
          set({ messages, currentSessionId: id, error: null });
          localStorage.setItem('chat-current-session', id);
          return true;
        } catch (error) {
          console.error('加载会话消息失败:', error);
          return false;
        }
      },

      // 删除会话(后端按归属删消息 + 本地列表移除); 删的是当前会话则清空聊天区
      removeSession: async (id) => {
        try {
          await chatApi.removeConversation(id);
        } catch (error) {
          console.error('删除会话失败:', error);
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