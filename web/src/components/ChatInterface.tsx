// 聊天界面组件 - Zustand + SSE(streamQuery) + Markdown
// 视觉对齐全局 indigo→violet 渐变设计语言; 入场动效与 KnowledgeBase/Monitor 一致(framer-motion)

import { useState, useEffect, useRef, useCallback } from 'react';
import { motion } from 'framer-motion';
import { useChatStore, type ChatMessage, type TraceItem } from '@/store/chatStore';
import { useAuthStore } from '@/store/authStore';
import { streamQuery } from '@/api/chat';
import {
  Bot, User, Sparkles, Plus, Send, Loader2, AlertCircle, Copy, Check,
  Wrench, BookOpen, Compass, Zap, Library
} from 'lucide-react';
import { Button } from '@/components/ui/button';
import { ThinkingTrace } from '@/components/ThinkingTrace';
import { cn } from '@/lib/utils';
import ReactMarkdown from 'react-markdown';
import { Prism as SyntaxHighlighter } from 'react-syntax-highlighter';
import { oneDark } from 'react-syntax-highlighter/dist/esm/styles/prism';
import remarkGfm from 'remark-gfm';
import remarkBreaks from 'remark-breaks';
import rehypeHighlight from 'rehype-highlight';
import rehypeRaw from 'rehype-raw';

// 源码显示组件
interface SourceDisplayProps {
  sources: Array<{
    id: string;
    content: string;
    score?: number;
    metadata?: Record<string, any>;
  }>;
  onSourceClick?: (source: any) => void;
}

export function SourceDisplay({ sources, onSourceClick }: SourceDisplayProps) {
  const [copiedId, setCopiedId] = useState<string | null>(null);

  if (!sources || sources.length === 0) return null;

  const handleCopy = async (text: string, id: string) => {
    try {
      await navigator.clipboard.writeText(text);
      setCopiedId(id);
      setTimeout(() => setCopiedId(null), 2000);
    } catch (error) {
      console.error('复制失败:', error);
    }
  };

  return (
    <div className="mt-4 p-4 bg-muted/50 rounded-lg border border-border">
      <div className="flex items-center justify-between mb-3">
        <h4 className="text-sm font-semibold text-foreground">📚 参考资料</h4>
        <span className="text-xs text-muted-foreground">{sources.length} 个来源</span>
      </div>

      <div className="space-y-2">
        {sources.map((source, index) => (
          <div
            key={source.id}
            className="p-3 bg-card rounded border border-border hover:border-primary/40 transition-colors cursor-pointer"
            onClick={() => onSourceClick?.(source)}
          >
            <div className="flex items-start justify-between">
              <div className="flex-1">
                <div className="flex items-center gap-2 mb-1">
                  <span className="text-xs font-mono text-muted-foreground">#{index + 1}</span>
                  {source.score && (
                    <span className="text-xs text-primary">
                      相关度: {(source.score * 100).toFixed(1)}%
                    </span>
                  )}
                </div>
                <p className="text-sm text-foreground/80 line-clamp-2">
                  {source.content.length > 150
                    ? source.content.substring(0, 150) + '...'
                    : source.content}
                </p>
                {source.metadata && (
                  <div className="mt-2 flex gap-2">
                    {source.metadata.domain && (
                      <span className="text-xs bg-accent text-accent-foreground px-2 py-0.5 rounded">
                        {source.metadata.domain}
                      </span>
                    )}
                    {source.metadata.source && (
                      <span className="text-xs bg-violet-500/10 text-violet-600 px-2 py-0.5 rounded">
                        {source.metadata.source}
                      </span>
                    )}
                  </div>
                )}
              </div>
              <button
                onClick={() => handleCopy(source.content, source.id)}
                className="ml-2 p-1.5 hover:bg-accent rounded transition-colors"
                title="复制内容"
              >
                {copiedId === source.id ? (
                  <Check className="w-4 h-4 text-emerald-600" />
                ) : (
                  <Copy className="w-4 h-4 text-muted-foreground" />
                )}
              </button>
            </div>
          </div>
        ))}
      </div>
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
  return (
    <div className={`chat-prose prose prose-sm max-w-none ${className}`}>
      <ReactMarkdown
        remarkPlugins={[remarkGfm, remarkBreaks]}
        rehypePlugins={[rehypeHighlight, rehypeRaw]}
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
  kb_grounded: { label: '知识库回答', cls: 'bg-emerald-500/10 text-emerald-600' },
  non_kb: { label: '直接回复', cls: 'bg-sky-500/10 text-sky-600' },
  tool: { label: '工具回答', cls: 'bg-violet-500/10 text-violet-600' },
  planned: { label: '多源编排', cls: 'bg-violet-500/10 text-violet-600' },
  fallback_unverified: { label: '降级回答(未经校验)', cls: 'bg-amber-500/10 text-amber-600' },
  refused: { label: '已拒绝', cls: 'bg-destructive/10 text-destructive' },
};

// 助手消息气泡(头像 + 执行过程时间轴 + Markdown + 来源徽章 + hover复制/时间戳 + 错误态)
function AssistantBubble({ message }: { message: ChatMessage }) {
  const [copied, setCopied] = useState(false);
  const content = message.content || '';
  const time =
    message.timestamp instanceof Date && !isNaN(message.timestamp.getTime())
      ? message.timestamp.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' })
      : null;
  const sourceMeta = message.source ? SOURCE_META[message.source] : null;

  const handleCopy = async () => {
    try {
      await navigator.clipboard.writeText(content);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch (error) {
      console.error('复制失败:', error);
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
          {message.sources && message.sources.length > 0 && (
            <SourceDisplay sources={message.sources} />
          )}
          {!message.isStreaming && (sourceMeta || (message.retryCount ?? 0) > 0 || (message.citationCount ?? 0) > 0) && (
            <div className="mt-3 flex flex-wrap items-center gap-1.5 border-t border-border/60 pt-2.5">
              {sourceMeta && (
                <span className={`rounded-full px-2 py-0.5 text-xs ${sourceMeta.cls}`}>{sourceMeta.label}</span>
              )}
              {(message.retryCount ?? 0) > 0 && (
                <span className="rounded-full bg-amber-500/10 px-2 py-0.5 text-xs text-amber-600">
                  自纠 {message.retryCount} 次
                </span>
              )}
              {(message.citationCount ?? 0) > 0 && (
                <span className="rounded-full bg-muted px-2 py-0.5 text-xs text-muted-foreground">
                  引用 {message.citationCount} 处
                </span>
              )}
              {message.grounded === false && message.source === 'fallback_unverified' && (
                <span className="text-xs text-muted-foreground/70">答案可能不完整</span>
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
              title="复制回答"
            >
              {copied ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
              {copied ? '已复制' : '复制'}
            </button>
          )}
        </div>
      </div>
    </div>
  );
}

// 欢迎屏建议卡片
const SUGGESTIONS = [
  { icon: Wrench, title: '技术介绍', desc: '了解DeepRAG技术栈', prompt: 'DeepRAG的检索层用了什么技术？' },
  { icon: BookOpen, title: '使用指南', desc: '学习知识库操作', prompt: '如何使用知识库功能？' },
  { icon: Compass, title: '功能概览', desc: '探索系统功能', prompt: '系统支持哪些功能？' },
];

// 对话模式(与后端QueryRequest.mode对齐): quick走工具agent / kb走检索链路 / agent智能路由
type ChatMode = 'quick' | 'kb' | 'agent';
const MODES: { key: ChatMode; label: string; icon: typeof Zap; tip: string; accent: string }[] = [
  { key: 'quick', label: '快速问答', icon: Zap, accent: 'text-amber-300', tip: '直接调用工具获取实时信息（天气/计算/联网搜索等），不检索知识库' },
  { key: 'kb', label: '知识库', icon: Library, accent: 'text-indigo-300', tip: '先检索知识库证据再生成回答，含证据评估、引用校验与自动纠错' },
  { key: 'agent', label: '智能体', icon: Sparkles, accent: 'text-violet-300', tip: '自动判断复杂度：简单问题走工具，复杂问题规划多步并组合多源信息' },
];

// thought事件 → 追加型TraceItem(不含id/ts, 由appendTrace生成) | {patch:true}工具完成回填 | null忽略
function thoughtToTrace(t: import('@/api/chat').ThoughtEvent): Omit<TraceItem, 'id' | 'ts'> | { patch: true } | null {
  if (t.tag === 'tool_call') {
    // 发起事件(后端固定result="(执行中)"); 其余为完成事件→回填(call_id配对, 同名兜底)
    if (t.result === '(执行中)') {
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
    loadSessions
  } = useChatStore();

  const [mode, setMode] = useState<ChatMode>(
    () => (localStorage.getItem('chat-mode') as ChatMode) || 'quick'
  );
  const messagesEndRef = useRef<HTMLDivElement>(null);
  const scrollRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLTextAreaElement>(null);
  const isNearBottomRef = useRef(true);

  // 切换模式并持久化
  const changeMode = (m: ChatMode) => {
    setMode(m);
    localStorage.setItem('chat-mode', m);
  };

  // 加载会话列表
  useEffect(() => {
    loadSessions();
  }, [loadSessions]);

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
  const handleSendMessage = async () => {
    if (!currentInput.trim() || isLoading || isStreaming) return;

    const question = currentInput.trim();
    setCurrentInput('');
    setLoading(true);
    setStreaming(true);
    setError(null);
    isNearBottomRef.current = true; // 用户主动发送, 恢复滚动跟随

    addMessage({ role: 'user', content: question });
    const assistantId = addMessage({ role: 'assistant', content: '', sources: [] });

    try {
      const done = await streamQuery(
        { question, conversation_id: currentSessionId || undefined, mode },
        (s) =>
          appendTrace(assistantId, { kind: 'step', node: s.node, title: s.title, detail: s.detail }),
        (t) => {
          const item = thoughtToTrace(t);
          if (!item) return;
          if ('patch' in item) {
            // 工具完成事件: 按callId(优先)或工具名回填结果
            patchRunningTool(assistantId, t.call_id ?? undefined, t.name || 'tool', t.result || '');
          } else {
            appendTrace(assistantId, item);
          }
        },
        (tok) => appendToMessage(assistantId, tok)
      );
      updateMessage(assistantId, {
        content: done.answer,
        isStreaming: false,
        source: done.source,
        grounded: done.grounded,
        retryCount: done.retry_count,
        citationCount: done.citations?.length ?? 0,
      });
      // 后端done事件返回真实conversation_id, 后续消息携带它以保持多轮上下文
      setCurrentSession(done.conversation_id);
      loadSessions();
    } catch (err) {
      const raw = err instanceof Error ? err.message : '';
      // 401: token失效 → 登出并回到登录页(ProtectedRoute自动接管)
      if (raw.includes('401')) {
        useAuthStore.getState().logout();
        return;
      }
      const msg = raw ? '请求失败,请稍后重试' : '网络请求失败';
      updateMessage(assistantId, { error: msg, isStreaming: false });
      setError(msg);
    } finally {
      setLoading(false);
      setStreaming(false);
    }
  };

  // 处理键盘事件
  const handleKeyDown = (e: React.KeyboardEvent) => {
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
      <div className="flex items-center justify-between px-6 py-3 bg-card/80 backdrop-blur border-b border-border">
        <div className="flex items-center gap-3">
          <div className="flex h-9 w-9 items-center justify-center rounded-lg bg-gradient-to-br from-indigo-500 to-violet-500 shadow-md">
            <Sparkles className="h-5 w-5 text-white" />
          </div>
          <div>
            <h1 className="text-lg font-semibold leading-tight text-foreground">DeepRAG 智能助手</h1>
            <p className="text-xs text-muted-foreground">检索知识库 · 解答问题 · 提供分析</p>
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
          新对话
        </Button>
      </div>

      {/* 主聊天区域 */}
      <div className="flex-1 overflow-hidden">
        <div className="h-full max-w-4xl mx-auto flex flex-col">
          {/* 消息列表 */}
          <div
            ref={scrollRef}
            onScroll={handleScroll}
            className="flex-1 overflow-y-auto p-6 space-y-6"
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
                  欢迎使用 DeepRAG 智能助手
                </motion.h2>
                <motion.p
                  initial={{ opacity: 0, y: 8 }}
                  animate={{ opacity: 1, y: 0 }}
                  transition={{ delay: 0.1, duration: 0.3 }}
                  className="mb-8 text-muted-foreground"
                >
                  我是您的AI助手，可以帮您检索知识库、解答问题、提供分析
                </motion.p>
                <div className="grid w-full max-w-2xl grid-cols-1 gap-4 md:grid-cols-3">
                  {SUGGESTIONS.map((s, i) => (
                    <motion.button
                      key={s.title}
                      initial={{ opacity: 0, y: 8 }}
                      animate={{ opacity: 1, y: 0 }}
                      transition={{ delay: 0.15 + i * 0.06, duration: 0.3 }}
                      onClick={() => setCurrentInput(s.prompt)}
                      className="group overflow-hidden rounded-lg border border-border bg-card p-4 text-left transition-all hover:-translate-y-1 hover:border-primary/40 hover:shadow-lg"
                    >
                      <div className="-mx-4 -mt-4 mb-4 h-1 rounded-t-lg bg-gradient-to-r from-indigo-500 to-violet-500 opacity-50 transition-opacity group-hover:opacity-100" />
                      <div className="mb-1 flex items-center gap-2">
                        <s.icon className="h-4 w-4 text-primary" />
                        <span className="text-sm font-medium text-foreground">{s.title}</span>
                      </div>
                      <div className="text-xs text-muted-foreground">{s.desc}</div>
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

            {/* 加载指示器: 仅在还没有任何执行轨迹时显示(有轨迹后由时间轴接管等待态) */}
            {isLoading && !isStreaming && (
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
          <div className="border-t border-border bg-card/80 backdrop-blur px-6 py-4">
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
                    {m.label}
                  </button>
                  {/* 悬浮简介卡片: 标题行(图标+模式名+当前态) + 描述; scale+fade出场 */}
                  <span
                    role="tooltip"
                    className="pointer-events-none absolute bottom-full left-1/2 z-20 mb-2.5 w-64 -translate-x-1/2 translate-y-1.5 scale-95 rounded-xl border border-white/10 bg-foreground/95 px-3.5 py-3 text-left opacity-0 shadow-xl shadow-foreground/25 backdrop-blur-sm transition-all duration-200 ease-out group-hover:translate-y-0 group-hover:scale-100 group-hover:opacity-100"
                  >
                    <span className="mb-1.5 flex items-center gap-1.5">
                      <m.icon className={cn('h-3.5 w-3.5', m.accent)} />
                      <span className="text-xs font-semibold text-background">{m.label}</span>
                      {mode === m.key && (
                        <span className="ml-auto rounded-full bg-primary/25 px-1.5 py-0.5 text-[10px] font-medium text-indigo-200">
                          当前模式
                        </span>
                      )}
                    </span>
                    <span className="block text-[11px] leading-relaxed text-background/75">{m.tip}</span>
                    <span className="absolute left-1/2 top-full -mt-1.5 h-2.5 w-2.5 -translate-x-1/2 rotate-45 border-b border-r border-white/10 bg-foreground/95" />
                  </span>
                </div>
              ))}
            </div>
            <div className="flex items-end gap-3 rounded-2xl border border-border bg-card p-3 shadow-sm transition-all focus-within:border-primary/40 focus-within:ring-2 focus-within:ring-primary/20">
              <textarea
                ref={inputRef}
                value={currentInput}
                onChange={(e) => setCurrentInput(e.target.value)}
                onKeyDown={handleKeyDown}
                placeholder="输入您的问题..."
                className="max-h-[200px] min-h-[44px] flex-1 resize-none bg-transparent p-2 text-sm placeholder:text-muted-foreground/70 focus:outline-none"
                disabled={isLoading || isStreaming}
                rows={1}
              />
              <Button
                onClick={handleSendMessage}
                disabled={!currentInput.trim() || isLoading || isStreaming}
                variant="gradient"
                size="icon"
                className="h-11 w-11 shrink-0 rounded-xl"
                title="发送"
              >
                {isLoading || isStreaming ? (
                  <Loader2 className="h-5 w-5 animate-spin" />
                ) : (
                  <Send className="h-5 w-5" />
                )}
              </Button>
            </div>

            {/* 提示文本 */}
            <p className="mt-2 text-center text-xs text-muted-foreground/70">
              Enter 发送 · Shift+Enter 换行 · 执行过程实时展示于回答上方
            </p>
          </div>
        </div>
      </div>
    </div>
  );
}

export default ChatInterface;
