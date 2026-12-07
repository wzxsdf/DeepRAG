import { t } from "@/lib/i18n"
// 全局错误边界 - 渲染异常白屏兜底(提供重试与回聊天页)
// main.tsx 中包裹 Router; 捕获子树渲染错误, 不拦截事件回调(异步错误由调用方处理)

import { Component, type ReactNode } from 'react';
import { Bot, RefreshCw, MessageSquare } from 'lucide-react';

interface Props {
  children: ReactNode;
}

interface State {
  error: Error | null;
}

export class ErrorBoundary extends Component<Props, State> {
  state: State = { error: null };

  static getDerivedStateFromError(error: Error): State {
    return { error };
  }

  componentDidCatch(error: Error, info: { componentStack?: string }) {
    console.error(t('error.renderFailed'), error, info.componentStack);
  }

  render() {
    if (this.state.error) {
      return (
        <div className="flex h-dvh flex-col items-center justify-center gap-4 bg-background p-6 text-center">
          <div className="flex h-14 w-14 items-center justify-center rounded-2xl bg-destructive/10">
            <Bot className="h-7 w-7 text-destructive" />
          </div>
          <div>
            <h1 className="text-lg font-semibold text-foreground">{t('error.title')}</h1>
            <p className="mt-1 max-w-md text-sm text-muted-foreground">
              {t('error.body', { message: this.state.error.message || t('error.unknown') })}
            </p>
          </div>
          <div className="flex gap-2">
            <button
              onClick={() => this.setState({ error: null })}
              className="flex items-center gap-1.5 rounded-lg bg-gradient-to-br from-indigo-500 to-violet-500 px-4 py-2 text-sm font-medium text-white shadow-md"
            >
              <RefreshCw className="h-3.5 w-3.5" /> {t('error.retry')}
            </button>
            <button
              onClick={() => { window.location.href = '/chat'; }}
              className="flex items-center gap-1.5 rounded-lg border border-border px-4 py-2 text-sm font-medium text-foreground"
            >
              <MessageSquare className="h-3.5 w-3.5" /> {t('error.backToChat')}
            </button>
          </div>
        </div>
      );
    }
    return this.props.children;
  }
}
