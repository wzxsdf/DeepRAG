import { locale, t, useLang } from "@/lib/i18n"
// 全局侧栏·历史会话区 - 嵌在 RootLayout 菜单栏内(nav下方), 全页面可见
// 点击 → 跳转 /chat 并回填历史消息; 流式进行中禁止切换/删除

import { useState } from 'react';
import { useLocation, useNavigate } from 'react-router-dom';
import { MessageSquare, Trash2, Loader2 } from 'lucide-react';
import { useChatStore } from '@/store/chatStore';
import { cn } from '@/lib/utils';

// 相对时间: 刚刚/N分钟前/N小时前/N天前/日期
function relativeTime(d: Date): string {
  const diff = Date.now() - d.getTime();
  if (isNaN(diff)) return '';
  const m = Math.floor(diff / 60000);
  if (m < 1) return t('time.justNow');
  if (m < 60) return t('sidebar.minutesAgo', { n: m });
  const h = Math.floor(m / 60);
  if (h < 24) return t('sidebar.hoursAgo', { n: h });
  const day = Math.floor(h / 24);
  if (day < 7) return t('sidebar.daysAgo', { n: day });
  return d.toLocaleDateString(locale(), { month: 'numeric', day: 'numeric' });
}

export function SidebarSessions({ onNavigate }: { onNavigate?: () => void }) {
  useLang();
  const { sessions, currentSessionId, isStreaming, loadConversation, removeSession } = useChatStore();
  const navigate = useNavigate();
  const location = useLocation();
  const [loadingId, setLoadingId] = useState<string | null>(null);

  const handleSelect = async (id: string) => {
    if (id === currentSessionId || isStreaming || loadingId) return;
    setLoadingId(id);
    if (location.pathname !== '/chat') navigate('/chat');
    await loadConversation(id);
    // 移动端抽屉: 选择会话后收起
    onNavigate?.();
    setLoadingId(null);
  };

  const handleDelete = async (e: React.MouseEvent, id: string) => {
    e.stopPropagation();
    if (isStreaming) return;
    if (!window.confirm(t('sidebar.deleteConfirm'))) return;
    await removeSession(id);
  };

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className="flex items-center justify-between px-5 pb-1 pt-4">
        <span className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">{t('sidebar.history')}</span>
      </div>
      <div className="min-h-0 flex-1 overflow-y-auto px-2 pb-2">
        {sessions.length === 0 ? (
          <div className="flex flex-col items-center gap-2 px-4 py-8 text-center text-xs text-muted-foreground">
            <MessageSquare className="h-5 w-5 opacity-40" />
            {t('sidebar.empty')}
          </div>
        ) : (
          <div className="space-y-0.5">
            {sessions.map((s) => {
              const active = s.id === currentSessionId;
              return (
                <div
                  key={s.id}
                  onClick={() => handleSelect(s.id)}
                  className={cn(
                    'group flex cursor-pointer items-start gap-2 rounded-lg px-2.5 py-2 transition-colors',
                    active ? 'bg-primary/10' : 'hover:bg-accent'
                  )}
                >
                  {loadingId === s.id ? (
                    <Loader2 className="mt-0.5 h-3.5 w-3.5 shrink-0 animate-spin text-primary" />
                  ) : (
                    <MessageSquare
                      className={cn('mt-0.5 h-3.5 w-3.5 shrink-0', active ? 'text-primary' : 'text-muted-foreground/60')}
                    />
                  )}
                  <div className="min-w-0 flex-1">
                    <div
                      className={cn(
                        'truncate text-xs font-medium',
                        active ? 'text-primary' : 'text-foreground/85'
                      )}
                    >
                      {s.title || t('sidebar.newChat')}
                    </div>
                    <div className="mt-0.5 flex items-center gap-1.5 text-[10px] text-muted-foreground/70">
                      <span>{relativeTime(s.lastActivity)}</span>
                      <span>·</span>
                      <span>{t('sidebar.count', { n: s.messageCount })}</span>
                    </div>
                  </div>
                  <button
                    onClick={(e) => handleDelete(e, s.id)}
                    className={cn(
                      'mt-0.5 rounded p-1 text-muted-foreground/50 transition-all hover:bg-destructive/10 hover:text-destructive',
                      // 触屏无hover: 移动端常显, 桌面hover显
                      isStreaming ? 'hidden' : 'opacity-100 md:opacity-0 md:group-hover:opacity-100'
                    )}
                    title={t('sidebar.deleteTitle')}
                  >
                    <Trash2 className="h-3.5 w-3.5" />
                  </button>
                </div>
              );
            })}
          </div>
        )}
      </div>
    </div>
  );
}
