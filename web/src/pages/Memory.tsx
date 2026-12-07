import { locale, t, useLang } from "@/lib/i18n"
// 记忆管理页 - 长期记忆(agent_memory) + 用户画像facts(user_facts) + 整合器
// 后端已收紧为"仅本人"(JWT推导); 未启用时(metrics.memory空)显示引导卡

import { useState } from 'react';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { motion } from 'framer-motion';
import {
  Brain, Database, User, Clock, RefreshCw, Loader2, Pencil, Trash2,
  Plus, Sparkles, Info, Zap,
} from 'lucide-react';
import { memoryApi, type MemoryItem, type FactItem, type MemoryType } from '@/api/memory';
import { monitorApi } from '@/api/monitor';
import { Button } from '@/components/ui/button';
import { Badge } from '@/components/ui/badge';
import { Input } from '@/components/ui/input';
import {
  Dialog, DialogContent, DialogHeader, DialogTitle, DialogDescription, DialogFooter,
} from '@/components/ui/dialog';
import { toast } from 'sonner';
import { cn } from '@/lib/utils';

// memory_type → 中文标签与配色
const TYPE_META: Record<string, { label: string; cls: string }> = {
  episodic: { label: t('memory.episodic'), cls: 'bg-sky-500/10 text-sky-600' },
  semantic: { label: t('memory.semantic'), cls: 'bg-emerald-500/10 text-emerald-600' },
  procedural: { label: t('memory.procedural'), cls: 'bg-violet-500/10 text-violet-600' },
};

const TYPE_FILTERS: { key: MemoryType | ''; label: string }[] = [
  { key: '', label: t('common.all') },
  { key: 'episodic', label: t('memory.episodicShort') },
  { key: 'semantic', label: t('memory.semanticShort') },
  { key: 'procedural', label: t('memory.proceduralShort') },
];

function fmtTime(ts: string | null): string {
  if (!ts) return '-';
  const d = new Date(ts);
  return isNaN(d.getTime()) ? ts : d.toLocaleString(locale(), { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' });
}

// 编辑长期记忆弹窗(content + importance)
function EditMemoryDialog({ item, onClose }: { item: MemoryItem | null; onClose: () => void }) {
  const qc = useQueryClient();
  const [content, setContent] = useState(item?.content ?? '');
  const [importance, setImportance] = useState(String(item?.importance ?? 0.5));
  // item变化时同步表单初值(key=item.id保证重挂)
  const [editingId, setEditingId] = useState<string | null>(null);
  if (item && editingId !== item.id) {
    setEditingId(item.id);
    setContent(item.content);
    setImportance(String(item.importance));
  }

  const mut = useMutation({
    mutationFn: () => {
      // content变化→重embed提交content; 未变→仅importance(后端至少一个即可)
      const contentChanged = content.trim() !== (item?.content ?? '');
      const body: { content?: string; importance?: number } = contentChanged
        ? { content }
        : { importance: Math.min(1, Math.max(0, Number(importance) || 0)) };
      return memoryApi.update(item!.id, body);
    },
    onSuccess: (r) => {
      if (r.status === 'ok') {
        toast.success(t('memory.updated'));
        qc.invalidateQueries({ queryKey: ['memories'] });
        onClose();
      } else {
        toast.error(r.reason === 'forbidden' ? t('memory.noEditPermission') : t('common.updateFailed'));
      }
    },
    onError: () => toast.error(t('common.updateFailed')),
  });

  const contentChanged = content.trim() !== (item?.content ?? '');

  return (
    <Dialog open={!!item} onOpenChange={(v) => !v && onClose()}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>{t('memory.editTitle')}</DialogTitle>
          <DialogDescription>{t('memory.editHint')}</DialogDescription>
        </DialogHeader>
        <textarea
          value={content}
          onChange={(e) => setContent(e.target.value)}
          rows={4}
          className="w-full resize-none rounded-lg border border-border bg-background p-3 text-sm focus:outline-none focus:ring-2 focus:ring-primary/20"
          placeholder={t('memory.content')}
        />
        <div className="flex items-center gap-3">
          <span className="text-sm text-muted-foreground">{t('memory.importance')}</span>
          <input
            type="range" min={0} max={1} step={0.05}
            value={Number(importance) || 0}
            onChange={(e) => setImportance(e.target.value)}
            className="flex-1 accent-indigo-500"
          />
          <span className="w-10 text-right font-mono text-xs text-foreground">{(Number(importance) || 0).toFixed(2)}</span>
        </div>
        <DialogFooter>
          <Button variant="ghost" size="sm" onClick={onClose}>{t('common.cancel')}</Button>
          <Button
            variant="gradient" size="sm"
            disabled={!content.trim() || mut.isPending}
            onClick={() => mut.mutate()}
          >
            {mut.isPending && <Loader2 className="h-3.5 w-3.5 animate-spin" />}
            {t('common.save')}
          </Button>
        </DialogFooter>
        {/* content未变时提示将仅更新重要程度 */}
        {contentChanged ? null : (
          <p className="-mt-2 text-center text-[11px] text-muted-foreground/70">{t('memory.importanceOnly')}</p>
        )}
      </DialogContent>
    </Dialog>
  );
}

// 长期记忆条目卡
function MemoryCard({ item, onEdit, onDelete, index }: {
  item: MemoryItem; onEdit: () => void; onDelete: () => void; index: number;
}) {
  const meta = TYPE_META[item.memory_type] || { label: item.memory_type || t('common.unknown'), cls: 'bg-muted text-muted-foreground' };
  return (
    <motion.div
      initial={{ opacity: 0, y: 8 }}
      animate={{ opacity: 1, y: 0 }}
      transition={{ delay: Math.min(index * 0.03, 0.3), duration: 0.25 }}
      className="group rounded-xl border border-border bg-card p-4 transition-all hover:border-primary/40 hover:shadow-sm"
    >
      <div className="flex items-start gap-3">
        <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-gradient-to-br from-indigo-500 to-violet-500 shadow-sm">
          <Brain className="h-4 w-4 text-white" />
        </div>
        <div className="min-w-0 flex-1">
          <p className="break-words text-sm leading-relaxed text-foreground/90">{item.content}</p>
          <div className="mt-2 flex flex-wrap items-center gap-2 text-[11px] text-muted-foreground">
            <span className={cn('rounded-full px-2 py-0.5 font-medium', meta.cls)}>{meta.label}</span>
            <span className="flex items-center gap-1"><Clock className="h-3 w-3" />{fmtTime(item.created_at)}</span>
            <span>{t('memory.visits', { n: item.access_count })}</span>
          </div>
          <div className="mt-2 flex items-center gap-2">
            <span className="text-[11px] text-muted-foreground">{t('memory.importanceShort')}</span>
            <div className="h-1.5 w-28 overflow-hidden rounded-full bg-muted">
              <div
                className="h-full rounded-full bg-gradient-to-r from-indigo-500 to-violet-500"
                style={{ width: `${Math.round(Math.min(1, Math.max(0, item.importance)) * 100)}%` }}
              />
            </div>
            <span className="font-mono text-[11px] text-muted-foreground">{item.importance.toFixed(2)}</span>
          </div>
        </div>
        <div className="flex shrink-0 gap-1 opacity-0 transition-opacity group-hover:opacity-100 max-md:opacity-100">
          <button onClick={onEdit} className="rounded-md p-1.5 text-muted-foreground transition-colors hover:bg-accent hover:text-foreground" title={t('common.edit')}>
            <Pencil className="h-3.5 w-3.5" />
          </button>
          <button onClick={onDelete} className="rounded-md p-1.5 text-muted-foreground transition-colors hover:bg-destructive/10 hover:text-destructive" title={t('common.delete')}>
            <Trash2 className="h-3.5 w-3.5" />
          </button>
        </div>
      </div>
    </motion.div>
  );
}

// 用户画像 facts 条目
function FactCard({ fact, onEdit, onDelete, index }: {
  fact: FactItem; onEdit: () => void; onDelete: () => void; index: number;
}) {
  return (
    <motion.div
      initial={{ opacity: 0, y: 8 }}
      animate={{ opacity: 1, y: 0 }}
      transition={{ delay: Math.min(index * 0.03, 0.3), duration: 0.25 }}
      className="group flex items-center gap-3 rounded-lg border border-border/60 bg-muted/30 px-3 py-2.5"
    >
      <User className="h-3.5 w-3.5 shrink-0 text-primary" />
      <div className="min-w-0 flex-1">
        <span className="rounded bg-primary/10 px-1.5 py-0.5 font-mono text-[11px] text-primary">{fact.fact_key}</span>
        <span className="ml-2 text-sm text-foreground/85">{fact.fact_value}</span>
      </div>
      <span className="shrink-0 text-[10px] text-muted-foreground/70">{fmtTime(fact.updated_at)}</span>
      <div className="flex shrink-0 gap-1 opacity-0 transition-opacity group-hover:opacity-100 max-md:opacity-100">
        <button onClick={onEdit} className="rounded-md p-1.5 text-muted-foreground transition-colors hover:bg-accent hover:text-foreground" title={t('common.edit')}>
          <Pencil className="h-3 w-3" />
        </button>
        <button onClick={onDelete} className="rounded-md p-1.5 text-muted-foreground transition-colors hover:bg-destructive/10 hover:text-destructive" title={t('common.delete')}>
          <Trash2 className="h-3 w-3" />
        </button>
      </div>
    </motion.div>
  );
}

// 新增/编辑 fact 弹窗
function FactDialog({ open, initial, onClose }: { open: boolean; initial: FactItem | null; onClose: () => void }) {
  const qc = useQueryClient();
  const [key, setKey] = useState('');
  const [value, setValue] = useState('');
  const [lastOpen, setLastOpen] = useState(false);
  if (open !== lastOpen) {
    setLastOpen(open);
    if (open) { setKey(initial?.fact_key ?? ''); setValue(initial?.fact_value ?? ''); }
  }

  const mut = useMutation({
    mutationFn: () => memoryApi.upsertFact(key, value),
    onSuccess: (r) => {
      if (r.status === 'ok') {
        toast.success(initial ? t('memory.profileUpdated') : t('memory.profileAdded'));
        qc.invalidateQueries({ queryKey: ['facts'] });
        qc.invalidateQueries({ queryKey: ['metrics'] });
        onClose();
      } else {
        toast.error(r.reason === 'forbidden' ? t('common.noPermission') : t('common.saveFailed'));
      }
    },
    onError: () => toast.error(t('common.saveFailed')),
  });

  return (
    <Dialog open={open} onOpenChange={(v) => !v && onClose()}>
      <DialogContent className="max-w-md">
        <DialogHeader>
          <DialogTitle>{initial ? t('memory.editFact') : t('memory.addFact')}</DialogTitle>
          <DialogDescription>{t('memory.factHint')}</DialogDescription>
        </DialogHeader>
        <div className="space-y-3">
          <Input value={key} onChange={(e) => setKey(e.target.value)} placeholder={t('memory.keyPlaceholder')} disabled={!!initial} />
          <Input value={value} onChange={(e) => setValue(e.target.value)} placeholder={t('memory.valuePlaceholder')} />
        </div>
        <DialogFooter>
          <Button variant="ghost" size="sm" onClick={onClose}>{t('common.cancel')}</Button>
          <Button variant="gradient" size="sm" disabled={!key.trim() || !value.trim() || mut.isPending} onClick={() => mut.mutate()}>
            {mut.isPending && <Loader2 className="h-3.5 w-3.5 animate-spin" />}
            {t('common.save')}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

export default function Memory() {
  useLang();
  const qc = useQueryClient();
  const [typeFilter, setTypeFilter] = useState<MemoryType | ''>('');
  const [editing, setEditing] = useState<MemoryItem | null>(null);
  const [factDialog, setFactDialog] = useState<{ open: boolean; initial: FactItem | null }>({ open: false, initial: null });

  const metrics = useQuery({ queryKey: ['metrics'], queryFn: monitorApi.metrics, refetchInterval: 30000 });
  const memories = useQuery({ queryKey: ['memories', typeFilter], queryFn: () => memoryApi.list(typeFilter || undefined) });
  const facts = useQuery({ queryKey: ['facts'], queryFn: memoryApi.facts });
  const consStatus = useQuery({ queryKey: ['consStatus'], queryFn: memoryApi.consolidateStatus, refetchInterval: (q) => q.state.data?.consolidator?.running ? 3000 : false });

  const consolidate = useMutation({
    mutationFn: memoryApi.consolidate,
    onSuccess: (r) => {
      if (r.skipped) { toast.error(t('memory.consolidationDisabled')); return; }
      toast.success(t('memory.consolidated', {
        deduped: r.stats?.deduped ?? 0,
        abstracted: r.stats?.abstracted ?? 0,
      }));
      qc.invalidateQueries({ queryKey: ['consStatus'] });
      qc.invalidateQueries({ queryKey: ['memories'] });
    },
    onError: () => toast.error(t('memory.consolidationFailed')),
  });

  const deleteMemory = useMutation({
    mutationFn: memoryApi.remove,
    onSuccess: (r) => {
      if (r.status === 'ok') {
        toast.success(t('memory.deleted'));
        qc.invalidateQueries({ queryKey: ['memories'] });
        qc.invalidateQueries({ queryKey: ['metrics'] });
      } else {
        toast.error(r.reason === 'forbidden' ? t('memory.noDeletePermission') : t('common.deleteFailed'));
      }
    },
    onError: () => toast.error(t('common.deleteFailed')),
  });

  const deleteFact = useMutation({
    mutationFn: memoryApi.removeFact,
    onSuccess: () => {
      toast.success(t('memory.profileDeleted'));
      qc.invalidateQueries({ queryKey: ['facts'] });
      qc.invalidateQueries({ queryKey: ['metrics'] });
    },
    onError: () => toast.error(t('common.deleteFailed')),
  });

  const memEnabled = !!metrics.data?.memory && Object.keys(metrics.data.memory).length > 0;
  const memItems = memories.data?.memories ?? [];
  const factItems = facts.data?.facts ?? [];
  const cons = consStatus.data?.consolidator;

  const kpis = [
    { icon: Brain, label: t('memory.longTerm'), value: metrics.data?.memory?.agent_memory_total, tone: 'from-indigo-500 to-violet-500' },
    { icon: User, label: t('memory.profileFacts'), value: metrics.data?.memory?.user_facts_total, tone: 'from-sky-500 to-indigo-500' },
    { icon: Database, label: t('memory.pendingQueue'), value: metrics.data?.memory?.queue_pending, tone: 'from-violet-500 to-fuchsia-500' },
  ];

  return (
    <div className="h-full overflow-y-auto">
      <div className="mx-auto max-w-5xl space-y-6 p-4 md:p-6">
        {/* 页头 */}
        <div className="flex items-center justify-between">
          <div>
            <h1 className="flex items-center gap-2 text-2xl font-bold text-foreground">
              <Brain className="h-6 w-6 text-primary" /> {t('memory.title')}
            </h1>
            <p className="mt-1 text-sm text-muted-foreground">{t('memory.subtitle')}</p>
          </div>
          <Button
            variant="gradient" size="sm"
            disabled={consolidate.isPending || cons?.running}
            onClick={() => consolidate.mutate()}
            title={t('memory.consolidateHint')}
          >
            {(consolidate.isPending || cons?.running) ? <Loader2 className="h-4 w-4 animate-spin" /> : <Sparkles className="h-4 w-4" />}
            {t('memory.consolidate')}
          </Button>
        </div>

        {/* 未启用引导 */}
        {!metrics.isLoading && !memEnabled && (
          <div className="flex items-start gap-3 rounded-xl border border-amber-500/30 bg-amber-500/5 p-4">
            <Info className="mt-0.5 h-5 w-5 shrink-0 text-amber-600" />
            <div className="text-sm text-foreground/80">
              <p className="font-medium text-amber-600">{t('memory.disabled')}</p>
              <p className="mt-1 text-muted-foreground">
                {t('memory.enableIn')}{' '}
                <code className="rounded bg-muted px-1.5 py-0.5 font-mono text-xs">.env</code>{' '}
                {t('memory.enableSet')}{' '}
                <code className="rounded bg-muted px-1.5 py-0.5 font-mono text-xs">MEMORY_LONG_TERM_ENABLED=true</code>{' '}
                {t('memory.enableAnd')}{' '}
                <code className="rounded bg-muted px-1.5 py-0.5 font-mono text-xs">MEMORY_AUTO_WRITE=true</code>{' '}
                {t('memory.enableAfter')}
                <code className="rounded bg-muted px-1.5 py-0.5 font-mono text-xs">agent_memory</code>
                {t('memory.enableTail')}
              </p>
            </div>
          </div>
        )}

        {/* 指标卡 */}
        <div className="grid grid-cols-3 gap-3 md:gap-4">
          {kpis.map((k, i) => (
            <motion.div
              key={k.label}
              initial={{ opacity: 0, y: 8 }}
              animate={{ opacity: 1, y: 0 }}
              transition={{ delay: i * 0.05, duration: 0.3 }}
              className="rounded-xl border border-border bg-card p-4 transition-all hover:-translate-y-0.5 hover:shadow-md"
            >
              <div className={cn('mb-2 flex h-8 w-8 items-center justify-center rounded-lg bg-gradient-to-br shadow-sm', k.tone)}>
                <k.icon className="h-4 w-4 text-white" />
              </div>
              <div className="text-2xl font-bold text-foreground">
                {memEnabled ? (k.value ?? 0) : <span className="text-muted-foreground/50">-</span>}
              </div>
              <div className="text-xs text-muted-foreground">{k.label}</div>
            </motion.div>
          ))}
        </div>

        {/* 长期记忆区 */}
        <div className="space-y-3">
          <div className="flex items-center justify-between">
            <h2 className="text-base font-semibold text-foreground">{t('memory.longTerm')}</h2>
            <div className="flex items-center gap-1">
              {TYPE_FILTERS.map((f) => (
                <button
                  key={f.key}
                  onClick={() => setTypeFilter(f.key)}
                  className={cn(
                    'rounded-full px-3 py-1 text-xs font-medium transition-colors',
                    typeFilter === f.key ? 'bg-accent text-accent-foreground shadow-sm' : 'text-muted-foreground hover:bg-muted'
                  )}
                >
                  {f.label}
                </button>
              ))}
            </div>
          </div>
          {memories.isLoading ? (
            <div className="flex justify-center py-10"><Loader2 className="h-5 w-5 animate-spin text-primary" /></div>
          ) : memories.data?.skipped ? (
            <div className="rounded-xl border border-border/60 bg-muted/30 p-8 text-center text-sm text-muted-foreground">{t('memory.disabled')}</div>
          ) : memItems.length === 0 ? (
            <div className="rounded-xl border border-border/60 bg-muted/30 p-8 text-center text-sm text-muted-foreground">
              {t('memory.empty')}
            </div>
          ) : (
            <div className="space-y-2">
              {memItems.map((m, i) => (
                <MemoryCard key={m.id} item={m} index={i}
                  onEdit={() => setEditing(m)}
                  onDelete={() => { if (window.confirm(t('memory.deleteConfirm'))) deleteMemory.mutate(m.id); }} />
              ))}
            </div>
          )}
        </div>

        {/* 用户画像区 */}
        <div className="space-y-3">
          <div className="flex items-center justify-between">
            <h2 className="text-base font-semibold text-foreground">{t('memory.profile')}</h2>
            <Button variant="outline" size="sm" onClick={() => setFactDialog({ open: true, initial: null })}>
              <Plus className="h-3.5 w-3.5" /> {t('memory.add')}
            </Button>
          </div>
          {facts.isLoading ? (
            <div className="flex justify-center py-10"><Loader2 className="h-5 w-5 animate-spin text-primary" /></div>
          ) : facts.data?.skipped ? (
            <div className="rounded-xl border border-border/60 bg-muted/30 p-8 text-center text-sm text-muted-foreground">{t('memory.profileDisabled')}</div>
          ) : factItems.length === 0 ? (
            <div className="rounded-xl border border-border/60 bg-muted/30 p-8 text-center text-sm text-muted-foreground">
              {t('memory.noFacts')}
            </div>
          ) : (
            <div className="space-y-2">
              {factItems.map((f, i) => (
                <FactCard key={f.fact_key} fact={f} index={i}
                  onEdit={() => setFactDialog({ open: true, initial: f })}
                  onDelete={() => { if (window.confirm(t('memory.deleteFactConfirm', { name: f.fact_key }))) deleteFact.mutate(f.fact_key); }} />
              ))}
            </div>
          )}
        </div>

        {/* 整合器状态 */}
        {cons && (
          <div className="rounded-xl border border-border bg-card p-4">
            <div className="flex items-center gap-2">
              <Zap className={cn('h-4 w-4', cons.running ? 'animate-pulse text-primary' : 'text-muted-foreground')} />
              <h3 className="text-sm font-semibold text-foreground">{t('memory.consolidator')}</h3>
              <Badge variant={cons.running ? 'default' : 'secondary'} className="ml-auto">
                {cons.running ? t('memory.running') : t('memory.idle')}
              </Badge>
            </div>
            <div className="mt-3 grid grid-cols-2 gap-3 text-xs text-muted-foreground md:grid-cols-4">
              <div>{t('memory.runsTotal', { n: cons.run_count })}</div>
              <div>{t('memory.lastRunAt', { time: fmtTime(cons.last_run_at) })}</div>
              <div>{t('memory.dedupCount', { n: cons.last_stats?.total_deduped ?? cons.last_stats?.deduped ?? 0 })}</div>
              <div>{t('memory.extractedCount', { n: cons.last_stats?.total_abstracted ?? cons.last_stats?.abstracted ?? 0 })}</div>
            </div>
            {cons.last_error && (
              <p className="mt-2 rounded bg-destructive/10 px-2 py-1 text-xs text-destructive">{cons.last_error}</p>
            )}
            <p className="mt-2 text-[11px] text-muted-foreground/70">
              {t('memory.consolidateNote')}
            </p>
          </div>
        )}

        <div className="flex items-center gap-1.5 pb-4 text-[11px] text-muted-foreground/60">
          <RefreshCw className="h-3 w-3" /> {t('memory.refreshNote')}
        </div>
      </div>

      {/* 编辑长期记忆弹窗 */}
      <EditMemoryDialog item={editing} onClose={() => setEditing(null)} />
      {/* 新增/编辑画像弹窗 */}
      <FactDialog open={factDialog.open} initial={factDialog.initial} onClose={() => setFactDialog({ open: false, initial: null })} />
    </div>
  );
}
