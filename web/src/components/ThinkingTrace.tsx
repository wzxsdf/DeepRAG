import { t, useLang } from "@/lib/i18n"
// Agent 执行过程时间轴 - 实时展示节点进度/检索明细/工具调用/规划
// streaming 中默认展开实时追加, 完成后自动折叠为摘要行

import { useEffect, useState } from 'react';
import { motion, AnimatePresence } from 'framer-motion';
import {
  Compass, RefreshCw, Search, Filter, PenLine, ShieldCheck,
  Wrench, Workflow, MessageSquare, ChevronRight, Loader2, Library
} from 'lucide-react';
import type { TraceItem } from '@/store/chatStore';
import { cn } from '@/lib/utils';

// step 节点图标映射
const STEP_ICON: Record<string, typeof Compass> = {
  entry: Compass,
  pre_rewrite: RefreshCw,
  rewrite: RefreshCw,
  retrieve: Search,
  grade: Filter,
  generate: PenLine,
  verify: ShieldCheck,
  tool_agent: Wrench,
  plan_agent: Workflow,
  reply_direct: MessageSquare,
};

// 摘要统计: 步数 + 工具调用次数
function summary(trace: TraceItem[]): string {
  const tools = trace.filter((item) => item.kind === 'tool').length;
  const base = t('trace.base', { n: trace.length });
  return tools > 0 ? t('trace.baseTools', { base, n: tools }) : base;
}

// 单条工具调用的参数紧凑展示
function toolArgs(args?: Record<string, unknown>): string {
  if (!args || Object.keys(args).length === 0) return '';
  try {
    return JSON.stringify(args, null, 0).slice(0, 120);
  } catch {
    return '';
  }
}

// 单条轨迹
function TraceRow({ item }: { item: TraceItem }) {
  const running = item.kind === 'tool' && (!item.result || item.result === t('chat.running'));

  const line = (() => {
    switch (item.kind) {
      case 'step': {
        const Icon = STEP_ICON[item.node || ''] || Compass;
        return (
          <>
            <Icon className="h-3.5 w-3.5 shrink-0 text-primary" />
            <span className="font-medium text-foreground/90">{item.title}</span>
            {item.detail && <span className="text-muted-foreground">· {item.detail}</span>}
          </>
        );
      }
      case 'tool':
        return (
          <>
            <Wrench className="h-3.5 w-3.5 shrink-0 text-violet-500" />
            <span className="font-medium text-foreground/90">
              {t('trace.callTool', { name: item.name ?? '' })}
              {toolArgs(item.args) && (
                <span className="ml-1 font-mono text-xs text-muted-foreground">{toolArgs(item.args)}</span>
              )}
            </span>
            {running ? (
              <Loader2 className="ml-auto h-3.5 w-3.5 shrink-0 animate-spin text-primary" />
            ) : (
              item.result && (
                <span className="mt-1 w-full rounded bg-muted/70 px-2 py-1 font-mono text-xs leading-relaxed text-foreground/70">
                  {item.result}
                </span>
              )
            )}
          </>
        );
      case 'retrieval':
        return (
          <>
            <Library className="h-3.5 w-3.5 shrink-0 text-primary" />
            <span className="font-medium text-foreground/90">
              {t('trace.search', { query: (item.query || '').slice(0, 40) })}
              <span className="ml-1 text-muted-foreground">{t('trace.hits', { n: item.found ?? 0 })}</span>
            </span>
            {item.snippets && item.snippets.length > 0 && (
              <div className="mt-1 w-full space-y-1">
                {item.snippets.slice(0, 3).map((s, i) => (
                  <div key={i} className="flex items-start gap-2 rounded bg-muted/50 px-2 py-1">
                    <span className="shrink-0 rounded bg-primary/10 px-1.5 py-0.5 font-mono text-[10px] text-primary">
                      {s.score.toFixed(3)}
                    </span>
                    <span className="line-clamp-1 text-xs text-foreground/70">{s.preview}</span>
                  </div>
                ))}
              </div>
            )}
          </>
        );
      case 'plan':
        return (
          <>
            <Workflow className="h-3.5 w-3.5 shrink-0 text-violet-500" />
            <span className="font-medium text-foreground/90">
              {t('trace.plan', { n: item.steps?.length ?? 0 })}
              {item.steps && (
                <span className="ml-1 text-muted-foreground">
                  {item.steps.map((s) => s.type).join(' → ')}
                </span>
              )}
            </span>
          </>
        );
      case 'plan_exec':
        return (
          <>
            <Workflow className="h-3.5 w-3.5 shrink-0 text-violet-500" />
            <span className="font-medium text-foreground/90">
              {t('trace.execute', { type: item.stepType ?? '' })}
              {item.arg && <span className="ml-1 font-mono text-xs text-muted-foreground">{String(item.arg).slice(0, 60)}</span>}
            </span>
            {item.result && (
              <span className="mt-1 w-full rounded bg-muted/70 px-2 py-1 font-mono text-xs leading-relaxed text-foreground/70">
                {item.result}
              </span>
            )}
          </>
        );
    }
  })();

  return (
    <motion.div
      initial={{ opacity: 0, y: 6 }}
      animate={{ opacity: 1, y: 0 }}
      transition={{ duration: 0.2 }}
      className={cn(
        'flex flex-wrap items-center gap-x-1.5 gap-y-1 rounded-md px-2 py-1.5 text-xs',
        running && 'bg-primary/5'
      )}
    >
      {line}
    </motion.div>
  );
}

interface ThinkingTraceProps {
  trace: TraceItem[];
  running: boolean; // 该消息是否仍在流式(决定默认展开态)
}

export function ThinkingTrace({ trace, running }: ThinkingTraceProps) {
  useLang();
  const [open, setOpen] = useState(running);

  // 流式结束自动折叠(答案接管视觉焦点), 可点击摘要行再展开
  useEffect(() => {
    if (!running) setOpen(false);
  }, [running]);

  if (trace.length === 0) return null;

  return (
    <div className="mb-3 rounded-xl border border-border/60 bg-muted/30">
      <button
        onClick={() => setOpen((v) => !v)}
        className="flex w-full items-center gap-1.5 px-3 py-2 text-left text-xs font-medium text-muted-foreground transition-colors hover:text-foreground"
      >
        <ChevronRight className={cn('h-3.5 w-3.5 transition-transform', open && 'rotate-90')} />
        {running ? (
          <span className="flex items-center gap-1.5">
            <Loader2 className="h-3 w-3 animate-spin text-primary" />
            {t('trace.running', { n: trace.length })}
          </span>
        ) : (
          summary(trace)
        )}
      </button>
      <AnimatePresence initial={false}>
        {open && (
          <motion.div
            initial={{ height: 0, opacity: 0 }}
            animate={{ height: 'auto', opacity: 1 }}
            exit={{ height: 0, opacity: 0 }}
            transition={{ duration: 0.2 }}
            className="overflow-hidden"
          >
            <div className="max-h-72 space-y-0.5 overflow-y-auto border-t border-border/40 px-1.5 py-1.5">
              {trace.map((item) => (
                <TraceRow key={item.id} item={item} />
              ))}
            </div>
          </motion.div>
        )}
      </AnimatePresence>
    </div>
  );
}

export default ThinkingTrace;
