import { locale, t, useLang, type MessageKey } from "@/lib/i18n"
// 聊天界面组件 - Zustand + SSE(streamQuery) + Markdown
// 视觉对齐全局 indigo→violet 渐变设计语言; 入场动效与 KnowledgeBase/Monitor 一致(framer-motion)

import { useState, useEffect, useRef, useCallback } from 'react';
import { motion } from 'framer-motion';
import { useChatStore, type ChatMessage, type TraceItem } from '@/store/chatStore';
import { useAuthStore } from '@/store/authStore';
import { streamQuery, type Citation } from '@/api/chat';
import { docApi } from '@/api/documents';
import { kbApi, type KbItem } from '@/api/kb';
import {
  Bot, User, Sparkles, Plus, Send, Loader2, AlertCircle, Copy, Check,
  Wrench, BookOpen, Compass, Zap, Library, Square, FileText, ChevronDown, RotateCcw
} from 'lucide-react';
import { Button } from '@/components/ui/button';
import { ThinkingTrace } from '@/components/ThinkingTrace';
import { cn } from '@/lib/utils';
import { toast } from 'sonner';
import ReactMarkdown from 'react-markdown';
import { Prism as SyntaxHighlighter } from 'react-syntax-highlighter';
import { oneDark } from 'react-syntax-highlighter/dist/esm/styles/prism';
import remarkGfm from 'remark-gfm';
import remarkBreaks from 'remark-breaks';

// 后端工具调用事件的固定占位 result(协议值, 不是界面文案); 中英文界面下都保持原样.
const RUNNING_RESULT = "\u6267\u884c\u4e2d"; // backend protocol placeholder, not UI copy

// 引用溯源卡片(done.citations: chunk片段预览+分数, 可跳原文PDF)
function CitationChips({ citations }: { citations: Citation[] }) {
  useLang();
  const [loadingId, setLoadingId] = useState<string | null>(null);
  if (!citations?.length) return null;

  const openSource = async (c: Citation) => {
    setLoadingId(c.chunk_id);
    try {
      const { url } = await docApi.preview(c.document_id);
      window.open(url, '_blank', 'noopener');
    } catch {
      toast.error(t('chat.previewFailed'));
    }
    setLoadingId(null);
  };

  return (
    <div className="mt-3 space-y-1.5 border-t border-border/60 pt-2.5">
      <div className="text-xs font-medium text-muted-foreground">{t('chat.citations', { n: citations.length })}</div>
      {citations.map((c, i) => (
        <div
          key={c.chunk_id + i}
          className="rounded-lg border border-border/60 bg-muted/30 px-3 py-2 transition-colors hover:border-primary/40"
        >
          <div className="flex items-center gap-2">
            <span className="rounded bg-primary/10 px-1.5 py-0.5 font-mono text-[10px] text-primary">[{i + 1}]</span>
            {typeof c.score === 'number' && c.score > 0 && (
              <span className="font-mono text-[10px] text-muted-foreground">{c.score.toFixed(3)}</span>
            )}
            {c.page > 0 && <span className="text-[10px] text-muted-foreground">{t('chat.page', { n: c.page })}</span>}
            <button
              onClick={() => openSource(c)}
              disabled={loadingId === c.chunk_id}
              className="ml-auto flex items-center gap-1 text-[10px] text-primary transition-colors hover:underline disabled:opacity-50"
              title={t('chat.openPdf')}
            >
              {loadingId === c.chunk_id ? (
                <Loader2 className="h-3 w-3 animate-spin" />
              ) : (
                <FileText className="h-3 w-3" />
              )}
              {t('chat.viewSource')}
            </button>
          </div>
          {c.preview && (
            <p className="mt-1 line-clamp-2 text-xs leading-relaxed text-foreground/70">{c.preview}</p>
          )}
        </div>
      ))}
    </div>
  );
}

// Markdown渲染器组件 (chat-prose: 见 index.css 的 typography 聊天定制覆盖)
interface MarkdownRendererProps {
  content: string;
  className?: string;
}

// react-markdown v9+ 的children是嵌套元素树, 递归提取纯文本给SyntaxHighlighter
function extractText(node: any): string {
  if (node == null || typeof node === 'boolean') return '';
  if (typeof node === 'string' || typeof node === 'number') return String(node);
  if (Array.isArray(node)) return node.map(extractText).join('');
  if (typeof node === 'object' && 'props' in node) return extractText(node.props?.children);
  return '';
}

export function MarkdownRenderer({ content, className = '' }: MarkdownRendererProps) {
  useLang();
  return (
    <div className={`chat-prose prose prose-sm max-w-none ${className}`}>
      <ReactMarkdown
        remarkPlugins={[remarkGfm, remarkBreaks]}
        components={{
          code({ className, children, ...props }: any) {
            const match = /language-(\w+)/.exec(className || '');
            const language = match ? match[1] : '';
            const text = extractText(children).replace(/\n$/, '');

            return match ? (
              <SyntaxHighlighter
                style={oneDark}
                language={language}
                PreTag="div"
                className="rounded-lg"
              >
                {text}
              </SyntaxHighlighter>
            ) : (
              <code className={className} {...props}>
                {children}
              </code>
            );
          },
          a({ href, children }) {
            return (
              <a
                href={href}
                target="_blank"
                rel="noopener noreferrer"
                className="text-primary hover:text-primary/80 underline"
              >
                {children}
              </a>
            );
          }
        }}
      >
        {content}
      </ReactMarkdown>
    </div>
  );
}

// 思考中指示器(三点跳动)
function TypingIndicator() {
  return (
    <div className="flex items-center gap-1.5 px-1 py-3">
      {[0, 1, 2].map((i) => (
        <span
          key={i}
          className="h-2 w-2 rounded-full bg-primary animate-typing-bounce"
          style={{ animationDelay: `${i * 0.15}s` }}
        />
      ))}
    </div>
  );
}

// 用户消息气泡
function UserBubble({ message }: { message: ChatMessage }) {
  return (
    <div className="flex items-start gap-3">
      <div className="max-w-3xl rounded-2xl rounded-br-sm bg-gradient-to-br from-indigo-500 to-violet-500 px-5 py-3.5 text-white shadow-md shadow-indigo-500/20">
        <div className="whitespace-pre-wrap break-words text-sm leading-relaxed">{message.content}</div>
      </div>
      <div className="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-primary/10 text-primary">
        <User className="h-5 w-5" />
      </div>
    </div>
  );
}

// done.source → 展示徽章文案
const SOURCE_META: Record<string, { label: string; cls: string }> = {
  kb_grounded: { label: t('chat.kbAnswer'), cls: 'bg-emerald-500/10 text-emerald-600' },
  non_kb: { label: t('chat.directAnswer'), cls: 'bg-sky-500/10 text-sky-600' },
  tool: { label: t('chat.toolAnswer'), cls: 'bg-violet-500/10 text-violet-600' },
  planned: { label: t('chat.multiSource'), cls: 'bg-violet-500/10 text-violet-600' },
  fallback_unverified: { label: t('chat.degraded'), cls: 'bg-amber-500/10 text-amber-600' },
  refused: { label: t('chat.refused'), cls: 'bg-destructive/10 text-destructive' },
};

// 助手消息气泡(头像 + 执行过程时间轴 + Markdown + 来源徽章 + hover复制/时间戳 + 错误态)
function AssistantBubble({ message }: { message: ChatMessage }) {
  const [copied, setCopied] = useState(false);
  const content = message.content || '';
  const time =
    message.timestamp instanceof Date && !isNaN(message.timestamp.getTime())
      ? message.timestamp.toLocaleTimeString(locale(), { hour: '2-digit', minute: '2-digit' })
      : null;
  const sourceMeta = message.source ? SOURCE_META[message.source] : null;

  const handleCopy = async () => {
    try {
      await navigator.clipboard.writeText(content);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch (error) {
      console.error(t('chat.copyFailed'), error);
    }
  };

  return (
    <div className="flex items-start gap-3">
      <div className="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-gradient-to-br from-indigo-500 to-violet-500 shadow-md shadow-indigo-500/20">
        <Bot className="h-5 w-5 text-white" />
      </div>
      <div className="group min-w-0 max-w-3xl">
        <div className="rounded-2xl rounded-tl-sm border border-border bg-card px-5 py-4 shadow-sm">
          {message.trace && message.trace.length > 0 && (
            <ThinkingTrace trace={message.trace} running={!!message.isStreaming} />
          )}
          {(content || !message.isStreaming) && (
            <MarkdownRenderer
              content={content + (message.isStreaming ? ' ▌' : '')}
              className="text-foreground"
            />
          )}
          {message.error && (
            <div className="mt-2 flex items-center gap-2 rounded-lg bg-destructive/10 px-3 py-2 text-sm text-destructive">
              <AlertCircle className="h-4 w-4 shrink-0" />
              <span>{message.error}</span>
            </div>
          )}
          {/* WP-05: 停止轮的部分回答是瞬态(未入服务端历史) — UI明示, 不与后续轮次的真实历史混淆 */}
          {message.stopped && !message.error && (
            <div className="mt-2 rounded-lg bg-amber-500/10 px-3 py-2 text-xs text-amber-600">
              {t('chat.stoppedUnsaved')}
            </div>
          )}
          {message.citations && message.citations.length > 0 && (
            <CitationChips citations={message.citations} />
          )}
          {!message.isStreaming && (sourceMeta || (message.retryCount ?? 0) > 0 || (message.citationCount ?? 0) > 0) && (
            <div className="mt-3 flex flex-wrap items-center gap-1.5 border-t border-border/60 pt-2.5">
              {sourceMeta && (
                <span className={`rounded-full px-2 py-0.5 text-xs ${sourceMeta.cls}`}>{sourceMeta.label}</span>
              )}
              {(message.retryCount ?? 0) > 0 && (
                <span className="rounded-full bg-amber-500/10 px-2 py-0.5 text-xs text-amber-600">
                  {t('chat.selfCorrected', { n: message.retryCount ?? 0 })}
                </span>
              )}
              {(message.citationCount ?? 0) > 0 && (
                <span className="rounded-full bg-muted px-2 py-0.5 text-xs text-muted-foreground">
                  {t('chat.citationCount', { n: message.citationCount ?? 0 })}
                </span>
              )}
              {message.grounded === false && message.source === 'fallback_unverified' && (
                <span className="text-xs text-muted-foreground/70">{t('chat.partial')}</span>
              )}
            </div>
          )}
        </div>
        <div className="mt-1 flex items-center gap-2 px-1 opacity-0 transition-opacity group-hover:opacity-100">
          {time && <span className="text-xs text-muted-foreground">{time}</span>}
          {content && !message.isStreaming && (
            <button
              onClick={handleCopy}
              className="flex items-center gap-1 text-xs text-muted-foreground transition-colors hover:text-primary"
              title={t('chat.copyAnswer')}
            >
              {copied ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
              {copied ? t('common.copied') : t('common.copy')}
            </button>
          )}
        </div>
      </div>
    </div>
  );
}

// 欢迎屏建议卡片(prompt全部被演示语料覆盖; 第三张卡演示知识库答不上时的诚实降级——项目的招牌特性)
const SUGGESTIONS = [
  { icon: Wrench, titleKey: 'chat.exKbTitle', descKey: 'chat.exKbDesc', promptKey: 'chat.exKbQuery' },
  { icon: BookOpen, titleKey: 'chat.exCrossTitle', descKey: 'chat.exCrossDesc', promptKey: 'chat.exCrossQuery' },
  { icon: Compass, titleKey: 'chat.exHonestTitle', descKey: 'chat.exHonestDesc', promptKey: 'chat.exHonestQuery' },
] as const;

// 对话模式(与后端QueryRequest.mode对齐): quick走工具agent / kb走检索链路 / agent智能路由
type ChatMode = 'quick' | 'kb' | 'agent';
const MODES: { key: ChatMode; labelKey: MessageKey; icon: typeof Zap; tipKey: MessageKey; accent: string }[] = [
  { key: 'quick', labelKey: 'chat.modeFast', icon: Zap, accent: 'text-amber-300', tipKey: 'chat.modeFastDesc' },
  { key: 'kb', labelKey: 'common.kb', icon: Library, accent: 'text-indigo-300', tipKey: 'chat.modeKbDesc' },
  { key: 'agent', labelKey: 'chat.modeAgent', icon: Sparkles, accent: 'text-violet-300', tipKey: 'chat.modeAgentDesc' },
];

// thought事件 → 追加型TraceItem(不含id/ts, 由appendTrace生成) | {patch:true}工具完成回填 | null忽略
function thoughtToTrace(t: import('@/api/chat').ThoughtEvent): Omit<TraceItem, 'id' | 'ts'> | { patch: true } | null {
  if (t.tag === 'tool_call') {
    // 发起事件(后端固定result="(执行中)"); 其余为完成事件→回填(call_id配对, 同名兜底)
    if (t.result === RUNNING_RESULT) {
      return { kind: 'tool', name: t.name, args: t.args, result: t.result, callId: t.call_id ?? undefined };
    }
    return { patch: true };
  }
  if (t.tag === 'retrieval') {
    return { kind: 'retrieval', query: t.query, found: t.found, snippets: t.snippets };
  }
  if (t.tag === 'plan') {
    return { kind: 'plan', steps: t.steps as TraceItem['steps'] };
  }
  if (t.tag === 'plan_exec') {
    return { kind: 'plan_exec', stepType: t.step_type, arg: t.arg, result: t.result };
  }
  return null;
}

// 主聊天界面组件
export function ChatInterface() {
  useLang();
  const {
    messages,
    currentInput,
    isLoading,
    isStreaming,
    error,
    currentSessionId,
    setCurrentInput,
    addMessage,
    updateMessage,
    appendToMessage,
    appendTrace,
    patchRunningTool,
    setLoading,
    setStreaming,
    setError,
    setCurrentSession,
    newChat,
    loadSessions,
    loadConversation,
    registerAbort,
    removeMessage
  } = useChatStore();

  const [mode, setMode] = useState<ChatMode>(
    () => (localStorage.getItem('chat-mode') as ChatMode) || 'quick'
  );
  // kb_ids 知识库范围选择(空=全部可见库, localStorage持久化)
  const [kbList, setKbList] = useState<KbItem[]>([]);
  const [selectedKbIds, setSelectedKbIds] = useState<string[]>(
    () => {
      try { return JSON.parse(localStorage.getItem('chat-kb-ids') || '[]'); }
      catch { return []; }
    }
  );
  const [kbOpen, setKbOpen] = useState(false);
  const messagesEndRef = useRef<HTMLDivElement>(null);
  const scrollRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLTextAreaElement>(null);
  const isNearBottomRef = useRef(true);
  const abortRef = useRef<AbortController | null>(null); // 停止生成

  // 切换模式并持久化
  const changeMode = (m: ChatMode) => {
    setMode(m);
    localStorage.setItem('chat-mode', m);
  };

  // 切换勾选的知识库并持久化
  const toggleKb = (id: string) => {
    setSelectedKbIds((prev) => {
      const next = prev.includes(id) ? prev.filter((k) => k !== id) : [...prev, id];
      localStorage.setItem('chat-kb-ids', JSON.stringify(next));
      return next;
    });
  };
  const clearKbSelection = () => {
    setSelectedKbIds([]);
    localStorage.setItem('chat-kb-ids', '[]');
  };

  // 恢复上次会话(刷新不丢当前对话); 会话列表由RootLayout全局拉取
  useEffect(() => {
    const saved = localStorage.getItem('chat-current-session');
    if (saved && useChatStore.getState().messages.length === 0) loadConversation(saved);
  }, [loadConversation]);

  useEffect(() => {
    kbApi.list()
      .then((list) => {
        setKbList(list);
        setSelectedKbIds((prev) => {
          const valid = prev.filter((id) => list.some((kb) => kb.id === id));
          if (valid.length !== prev.length) localStorage.setItem('chat-kb-ids', JSON.stringify(valid));
          return valid;
        });
      })
      .catch(() => { /* 知识库列表拉取失败: 选择器显示空态 */ });
  }, []);

  // 滚动位置跟踪: 用户上翻离开底部时不自动跟随
  const handleScroll = useCallback(() => {
    const el = scrollRef.current;
    if (!el) return;
    isNearBottomRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 80;
  }, []);

  const scrollToBottom = useCallback(() => {
    const el = scrollRef.current;
    if (!el || !isNearBottomRef.current) return;
    // 即时跟随: smooth动画期间的scroll事件会被handleScroll误判为用户上翻, 中断跟随链条
    el.scrollTop = el.scrollHeight;
  }, []);

  useEffect(() => {
    scrollToBottom();
  }, [messages, scrollToBottom]);

  // 处理发送消息: 走带鉴权的streamQuery, step/thought事件实时进执行时间轴, token逐字追加
  // override: 欢迎屏卡片一键发送(直接指定问题与kb模式, 不经输入框)
  // WP-05: epoch守卫 — 新对话/切会话/登出后, 旧流的迟到事件不得写回(避免旧session重新绑回/永久streaming)
  const handleSendMessage = async (override?: { text?: string; mode?: ChatMode },
                                   opts?: { skipUserMessage?: boolean; regenerate?: boolean }) => {
    const question = (override?.text ?? currentInput).trim();
    const sendMode = override?.mode ?? mode;
    if (!question || isLoading || isStreaming) return;

    setCurrentInput('');
    setLoading(true);
    setStreaming(true);
    setError(null);
    isNearBottomRef.current = true; // 用户主动发送, 恢复滚动跟随

    // WP-05: 重试路径复用已有用户消息(skipUserMessage), 不产生重复的用户消息
    if (!opts?.skipUserMessage) addMessage({ role: 'user', content: question, mode: sendMode });
    const assistantId = addMessage({ role: 'assistant', content: '' });

    const epoch = useChatStore.getState().requestEpoch;
    const isCurrent = () => useChatStore.getState().requestEpoch === epoch;
    // FIX-07: regenerate是后端可认知语义 — 有会话归属时后端不重复存user、替换末条assistant;
    // 无会话(上次未成功建会话)则按普通发送落库(本地已有用户气泡, 仍skipUserMessage防本地重复)
    const canRegenerate = !!opts?.regenerate && !!useChatStore.getState().currentSessionId;
    const runStream = (convId: string | null) =>
      streamQuery(
        {
          question,
          conversation_id: convId || undefined,
          mode: sendMode,
          ...(canRegenerate ? { regenerate: true } : {}),
          // 仅知识库模式携带勾选范围(空=全部可见库, 后端逐个校验可见性)
          ...(sendMode === 'kb' && selectedKbIds.length > 0 ? { kb_ids: selectedKbIds } : {})
        },
        (s) => { if (isCurrent()) appendTrace(assistantId, { kind: 'step', node: s.node, title: s.title, detail: s.detail }); },
        (t) => {
          if (!isCurrent()) return;
          const item = thoughtToTrace(t);
          if (!item) return;
          if ('patch' in item) {
            // 工具完成事件: 按callId(优先)或工具名回填结果
            patchRunningTool(assistantId, t.call_id ?? undefined, t.name || 'tool', t.result || '');
          } else {
            appendTrace(assistantId, item);
          }
        },
        (tok) => { if (isCurrent()) appendToMessage(assistantId, tok); },
        controller.signal
      );

    // 停止生成: AbortController, 点停止按钮abort(SSE读取中断→AbortError)
    const controller = new AbortController();
    abortRef.current = controller;
    registerAbort(controller);

    try {
      const done = await runStream(currentSessionId || null);
      if (!isCurrent()) return; // 已切会话/新对话: 迟到的done不得把旧session写回
      updateMessage(assistantId, {
        content: done.answer,
        isStreaming: false,
        source: done.source,
        grounded: done.grounded,
        retryCount: done.retry_count,
        citationCount: done.citations?.length ?? 0,
        citations: done.citations,
      });
      // 后端done事件返回真实conversation_id, 后续消息携带它以保持多轮上下文
      setCurrentSession(done.conversation_id);
      loadSessions();
    } catch (err: unknown) {
      if (!isCurrent()) return; // 迟到事件: 状态已由新的请求接管
      // 用户主动停止: 停止轮视为瞬态 — 部分回答标记"未计入历史"(服务端只存done的完整回答)
      if (err instanceof DOMException && err.name === 'AbortError') {
        const partial = useChatStore.getState().messages.find((m) => m.id === assistantId);
        updateMessage(assistantId, {
          isStreaming: false,
          stopped: !!(partial && partial.content),
          ...(partial && !partial.content ? { error: t('chat.stopped') } : {}),
        });
        return;
      }
      const raw = err instanceof Error ? err.message : '';
      // 401: token失效 → 清聊天状态+登出并回到登录页(ProtectedRoute自动接管)
      if (raw.includes('401')) {
        useChatStore.getState().resetForLogout();
        useAuthStore.getState().logout();
        return;
      }
      const msg = raw ? t('chat.requestFailed') : t('chat.networkFailed');
      updateMessage(assistantId, { error: msg, isStreaming: false });
      setError(msg);
    } finally {
      if (isCurrent()) {
        abortRef.current = null;
        registerAbort(null);
        setLoading(false);
        setStreaming(false);
      }
    }
  };

  // WP-05 + FIX-07: 重试/重新生成最后一条回答 — 保持原问题/会话归属/模式, 不重复插入用户消息.
  // FIX-07: regenerate=true → 后端不重复存user且替换末条assistant(刷新后无重复历史);
  // mode取自消息记录(历史恢复的mode来自服务端metadata), 原agent/quick问题不再一律回退kb
  const handleRetry = () => {
    if (isLoading || isStreaming) return;
    const msgs = useChatStore.getState().messages;
    const lastAssistant = [...msgs].reverse().find((m) => m.role === 'assistant');
    const lastUser = [...msgs].reverse().find((m) => m.role === 'user');
    if (!lastAssistant || !lastUser) return;
    removeMessage(lastAssistant.id);
    isNearBottomRef.current = true;
    handleSendMessage({ text: lastUser.content, mode: (lastUser.mode as ChatMode) || 'kb' },
                      { skipUserMessage: true,
                        regenerate: !!useChatStore.getState().currentSessionId });
  };

  // 停止生成
  const handleStop = () => {
    abortRef.current?.abort();
  };

  // 处理键盘事件(中文输入法选词回车不发送: isComposing守卫)
  const handleKeyDown = (e: React.KeyboardEvent) => {
    if (e.nativeEvent.isComposing) return;
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      handleSendMessage();
    }
  };

  // 创建新对话
  const handleNewChat = () => {
    isNearBottomRef.current = true;
    newChat();
  };

  return (
    <div className="flex flex-col flex-1 h-full bg-gradient-to-b from-indigo-50/60 via-white to-white">
      {/* 顶部导航栏 */}
      <div className="flex items-center justify-between px-3 md:px-6 py-3 bg-card/80 backdrop-blur border-b border-border">
        <div className="flex items-center gap-3">
          <div className="flex h-9 w-9 items-center justify-center rounded-lg bg-gradient-to-br from-indigo-500 to-violet-500 shadow-md">
            <Sparkles className="h-5 w-5 text-white" />
          </div>
          <div>
            <h1 className="text-lg font-semibold leading-tight text-foreground">{t('chat.title')}</h1>
            <p className="text-xs text-muted-foreground">{t('chat.subtitle')}</p>
          </div>
          {error && (
            <div className="flex items-center gap-2 text-sm text-destructive">
              <AlertCircle className="h-4 w-4" />
              <span>{error}</span>
            </div>
          )}
        </div>

        <Button variant="outline" size="sm" onClick={handleNewChat}>
          <Plus className="h-4 w-4" />
          {t('sidebar.newChat')}
        </Button>
      </div>

      {/* 主聊天区域 */}
      <div className="flex-1 overflow-hidden">
        <div className="h-full max-w-4xl mx-auto flex flex-col">
          {/* 消息列表 */}
          <div
            ref={scrollRef}
            onScroll={handleScroll}
            className="flex-1 overflow-y-auto p-3 md:p-6 space-y-6"
          >
            {messages.length === 0 ? (
              <div className="flex flex-col items-center justify-center h-full text-center px-4">
                <motion.div
                  initial={{ opacity: 0, scale: 0.9 }}
                  animate={{ opacity: 1, scale: 1 }}
                  transition={{ duration: 0.4, ease: 'easeOut' }}
                  className="mb-5 flex h-16 w-16 items-center justify-center rounded-2xl bg-gradient-to-br from-indigo-500 to-violet-500 shadow-lg shadow-indigo-500/30"
                >
                  <Bot className="h-9 w-9 text-white" />
                </motion.div>
                <motion.h2
                  initial={{ opacity: 0, y: 8 }}
                  animate={{ opacity: 1, y: 0 }}
                  transition={{ delay: 0.05, duration: 0.3 }}
                  className="mb-2 bg-gradient-to-r from-indigo-600 to-violet-600 bg-clip-text text-2xl font-bold text-transparent"
                >
                  {t('chat.welcomeTitle')}
                </motion.h2>
                <motion.p
                  initial={{ opacity: 0, y: 8 }}
                  animate={{ opacity: 1, y: 0 }}
                  transition={{ delay: 0.1, duration: 0.3 }}
                  className="mb-8 text-muted-foreground"
                >
                  {t('chat.welcomeBody')}
                </motion.p>
                <div className="grid w-full max-w-2xl grid-cols-1 gap-4 md:grid-cols-3">
                  {SUGGESTIONS.map((s, i) => (
                    <motion.button
                      key={s.titleKey}
                      initial={{ opacity: 0, y: 8 }}
                      animate={{ opacity: 1, y: 0 }}
                      transition={{ delay: 0.15 + i * 0.06, duration: 0.3 }}
                      onClick={() => {
                        // 一键演示: 切kb模式(持久化)并直接发送, 不经输入框
                        setMode('kb');
                        localStorage.setItem('chat-mode', 'kb');
                        handleSendMessage({ text: t(s.promptKey), mode: 'kb' });
                      }}
                      className="group overflow-hidden rounded-lg border border-border bg-card p-4 text-left transition-all hover:-translate-y-1 hover:border-primary/40 hover:shadow-lg"
                    >
                      <div className="-mx-4 -mt-4 mb-4 h-1 rounded-t-lg bg-gradient-to-r from-indigo-500 to-violet-500 opacity-50 transition-opacity group-hover:opacity-100" />
                      <div className="mb-1 flex items-center gap-2">
                        <s.icon className="h-4 w-4 text-primary" />
                        <span className="text-sm font-medium text-foreground">{t(s.titleKey)}</span>
                      </div>
                      <div className="text-xs text-muted-foreground">{t(s.descKey)}</div>
                    </motion.button>
                  ))}
                </div>
              </div>
            ) : (
              messages.map((message) => (
                <motion.div
                  key={message.id}
                  initial={{ opacity: 0, y: 8 }}
                  animate={{ opacity: 1, y: 0 }}
                  transition={{ duration: 0.25, ease: 'easeOut' }}
                  className={`flex ${message.role === 'user' ? 'justify-end' : 'justify-start'}`}
                >
                  {message.role === 'assistant' ? (
                    <AssistantBubble message={message} />
                  ) : (
                    <UserBubble message={message} />
                  )}
                </motion.div>
              ))
            )}

            {/* WP-05: 重试/重新生成(最后一条assistant回答) */}
            {(() => {
              const last = messages[messages.length - 1];
              if (!last || last.role !== 'assistant' || isStreaming || isLoading) return null;
              return (
                <div className="flex justify-end">
                  <button
                    onClick={handleRetry}
                    className="flex items-center gap-1 rounded-full border border-border px-3 py-1 text-xs text-muted-foreground transition-colors hover:bg-accent hover:text-foreground"
                  >
                    <RotateCcw className="h-3 w-3" /> {t('chat.retry')}
                  </button>
                </div>
              );
            })()}

            {/* 加载指示器: WP-05修掉永不显示的旧条件(isLoading&&!isStreaming同时翻转) —
                以"最后一条消息还是等待中的空assistant气泡(无内容无轨迹)"为准:
                首个step/token到来前有可见等待态, 有轨迹后由时间轴接管 */}
            {isLoading && (() => {
              const last = messages[messages.length - 1];
              return !!last && last.role === 'assistant' && !(last.content || '').length && !(last.trace?.length ?? 0);
            })() && (
              <div className="flex justify-start">
                <div className="flex items-start gap-3">
                  <div className="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-gradient-to-br from-indigo-500 to-violet-500 shadow-md shadow-indigo-500/20">
                    <Bot className="h-5 w-5 text-white" />
                  </div>
                  <div className="rounded-2xl rounded-tl-sm border border-border bg-card px-4 shadow-sm">
                    <TypingIndicator />
                  </div>
                </div>
              </div>
            )}

            <div ref={messagesEndRef} />
          </div>

          {/* 输入区域 */}
          <div className="border-t border-border bg-card/80 backdrop-blur px-3 md:px-6 py-4">
            {/* 模式选择器: 决定后端走工具agent(quick)/检索链路(kb)/智能路由(agent); 悬浮显示简介卡片 */}
            <div className="mb-2 flex items-center gap-1">
              {MODES.map((m) => (
                <div key={m.key} className="group relative">
                  <button
                    onClick={() => changeMode(m.key)}
                    disabled={isLoading || isStreaming}
                    className={cn(
                      'flex items-center gap-1.5 rounded-full px-3 py-1.5 text-xs font-medium transition-all disabled:opacity-50',
                      mode === m.key
                        ? 'bg-accent text-accent-foreground shadow-sm'
                        : 'text-muted-foreground hover:bg-muted hover:text-foreground'
                    )}
                  >
                    <m.icon className="h-3.5 w-3.5" />
                    {t(m.labelKey)}
                  </button>
                  {/* 悬浮简介卡片: 标题行(图标+模式名+当前态) + 描述; scale+fade出场 */}
                  <span
                    role="tooltip"
                    className="pointer-events-none absolute bottom-full left-1/2 z-20 mb-2.5 w-64 -translate-x-1/2 translate-y-1.5 scale-95 rounded-xl border border-white/10 bg-foreground/95 px-3.5 py-3 text-left opacity-0 shadow-xl shadow-foreground/25 backdrop-blur-sm transition-all duration-200 ease-out group-hover:translate-y-0 group-hover:scale-100 group-hover:opacity-100"
                  >
                    <span className="mb-1.5 flex items-center gap-1.5">
                      <m.icon className={cn('h-3.5 w-3.5', m.accent)} />
                      <span className="text-xs font-semibold text-background">{t(m.labelKey)}</span>
                      {mode === m.key && (
                        <span className="ml-auto rounded-full bg-primary/25 px-1.5 py-0.5 text-[10px] font-medium text-indigo-200">
                          {t('chat.currentMode')}
                        </span>
                      )}
                    </span>
                    <span className="block text-[11px] leading-relaxed text-background/75">{t(m.tipKey)}</span>
                    <span className="absolute left-1/2 top-full -mt-1.5 h-2.5 w-2.5 -translate-x-1/2 rotate-45 border-b border-r border-white/10 bg-foreground/95" />
                  </span>
                </div>
              ))}
              {/* kb模式: 知识库范围选择(勾选限定检索范围, 不选=检索全部可见库) */}
              {mode === 'kb' && (
                <div className="relative ml-1">
                  <button
                    onClick={() => setKbOpen((v) => !v)}
                    className="flex items-center gap-1.5 rounded-full border border-border/70 px-3 py-1.5 text-xs font-medium text-muted-foreground transition-colors hover:border-primary/40 hover:text-foreground"
                    title={t('chat.scope')}
                  >
                    <Library className="h-3.5 w-3.5 text-indigo-500" />
                    {selectedKbIds.length === 0
                      ? t('chat.allKb', { n: kbList.length })
                      : t('chat.selectedKb', { n: selectedKbIds.length })}
                    <ChevronDown className={cn('h-3 w-3 transition-transform', kbOpen && 'rotate-180')} />
                  </button>
                  {kbOpen && (
                    <>
                      <div className="fixed inset-0 z-10" onClick={() => setKbOpen(false)} />
                      <div className="absolute bottom-full left-0 z-20 mb-2 w-72 max-w-[calc(100vw-2rem)] rounded-xl border border-border bg-card p-2 shadow-xl">
                        <div className="px-2 pb-1.5 pt-1 text-[10px] text-muted-foreground">
                          {t('chat.scopeHint')}
                        </div>
                        {kbList.length === 0 ? (
                          <div className="px-2 py-3 text-center text-xs text-muted-foreground">{t('chat.noKb')}</div>
                        ) : (
                          <div className="max-h-56 space-y-0.5 overflow-y-auto">
                            {kbList.map((kb) => {
                              const checked = selectedKbIds.includes(kb.id);
                              return (
                                <button
                                  key={kb.id}
                                  onClick={() => toggleKb(kb.id)}
                                  className="flex w-full items-center gap-2 rounded-lg px-2 py-1.5 text-left transition-colors hover:bg-accent"
                                >
                                  <span
                                    className={cn(
                                      'flex h-3.5 w-3.5 shrink-0 items-center justify-center rounded border',
                                      checked ? 'border-primary bg-primary' : 'border-border'
                                    )}
                                  >
                                    {checked && <Check className="h-2.5 w-2.5 text-white" />}
                                  </span>
                                  <span className="min-w-0 flex-1 truncate text-xs text-foreground/85">{kb.name}</span>
                                  <span className="shrink-0 text-[10px] text-muted-foreground">
                                    {t('chat.docCount', { n: kb.doc_count })}
                                  </span>
                                </button>
                              );
                            })}
                          </div>
                        )}
                        {selectedKbIds.length > 0 && (
                          <button
                            onClick={clearKbSelection}
                            className="mt-1 w-full rounded-lg px-2 py-1.5 text-center text-[11px] text-muted-foreground transition-colors hover:bg-accent hover:text-foreground"
                          >
                            {t('chat.clearSelection')}
                          </button>
                        )}
                      </div>
                    </>
                  )}
                </div>
              )}
            </div>
            <div className="flex items-end gap-3 rounded-2xl border border-border bg-card p-3 shadow-sm transition-all focus-within:border-primary/40 focus-within:ring-2 focus-within:ring-primary/20">
              <textarea
                ref={inputRef}
                value={currentInput}
                onChange={(e) => setCurrentInput(e.target.value)}
                onKeyDown={handleKeyDown}
                placeholder={isStreaming ? t('chat.generatingHint') : t('chat.inputPlaceholder')}
                className="max-h-[200px] min-h-[44px] flex-1 resize-none bg-transparent p-2 text-sm placeholder:text-muted-foreground/70 focus:outline-none"
                rows={1}
              />
              {isLoading || isStreaming ? (
                // 流式期间: 发送按钮变停止按钮(中断SSE, 保留已生成内容)
                <Button
                  onClick={handleStop}
                  variant="outline"
                  size="icon"
                  className="h-11 w-11 shrink-0 rounded-xl border-destructive/40 text-destructive hover:bg-destructive/10 hover:text-destructive"
                  title={t('chat.stop')}
                >
                  <Square className="h-4 w-4 fill-current" />
                </Button>
              ) : (
                <Button
                  onClick={() => handleSendMessage()}
                  disabled={!currentInput.trim()}
                  variant="gradient"
                  size="icon"
                  className="h-11 w-11 shrink-0 rounded-xl"
                  title={t('chat.send')}
                >
                  <Send className="h-5 w-5" />
                </Button>
              )}
            </div>

            {/* 提示文本 */}
            <p className="mt-2 text-center text-xs text-muted-foreground/70">
              {t('chat.inputHint')}
            </p>
          </div>
        </div>
      </div>
    </div>
  );
}

export default ChatInterface;
