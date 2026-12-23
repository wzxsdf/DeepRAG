import { t, useLang } from "@/lib/i18n"
import { useQuery } from "@tanstack/react-query"
import { motion } from "framer-motion"
import { PieChart, Pie, Cell, ResponsiveContainer, Legend, Tooltip } from "recharts"
import { FileText, Database, MessageSquare, Hash, Activity, Server, Loader2, RotateCcw } from "lucide-react"
import { monitorApi } from "@/api/monitor"
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { cn } from "@/lib/utils"

const JOB_COLORS = ["#f59e0b", "#10b981", "#ef4444", "#6366f1", "#6b7280"]

export default function Monitor() {
  useLang();
  // WP-07: 加载/失败/重试显式呈现 — 不再用 0+绿色"实时"伪装成功
  const { data, isLoading, isError, refetch } = useQuery({ queryKey: ["metrics"], queryFn: monitorApi.metrics, refetchInterval: 30000, retry: 1 })

  const kpis = [
    { label: t('monitor.documents'), value: data?.documents ?? 0, icon: FileText, color: "from-blue-500 to-cyan-500" },
    { label: "Chunks", value: data?.chunks ?? 0, icon: Database, color: "from-violet-500 to-purple-500" },
    { label: t('monitor.conversations'), value: data?.conversations ?? 0, icon: MessageSquare, color: "from-emerald-500 to-teal-500" },
    { label: t('monitor.messages'), value: data?.messages ?? 0, icon: Hash, color: "from-amber-500 to-orange-500" },
  ]

  const jobData = data ? Object.entries(data.jobs).map(([name, value]) => ({ name, value })) : []

  return (
    <div className="h-full overflow-auto p-6">
      <div className="max-w-5xl mx-auto">
        <div className="mb-6 flex items-center justify-between">
          <motion.div initial={{ opacity: 0, x: -10 }} animate={{ opacity: 1, x: 0 }}>
            <h1 className="text-2xl font-bold">{t('monitor.title')}</h1>
            <p className="text-muted-foreground text-sm mt-1">{t('monitor.subtitle')}</p>
          </motion.div>
          {isLoading ? (
            <Badge variant="secondary" className="gap-1">
              <Loader2 className="h-3 w-3 animate-spin" /> {t('monitor.loading')}
            </Badge>
          ) : isError ? (
            <Badge variant="destructive" className="gap-1">
              <RotateCcw className="h-3 w-3" /> {t('monitor.loadFailed')}
              <button className="ml-1 underline" onClick={() => refetch()}>{t('monitor.retry')}</button>
            </Badge>
          ) : (
            <Badge variant="success" className="gap-1">
              <Activity className="h-3 w-3 animate-pulse" /> {t('monitor.live')}
            </Badge>
          )}
        </div>

        {/* KPI 卡片(数据未到时显示加载态而非0) */}
        <div className="grid grid-cols-2 md:grid-cols-4 gap-4 mb-6">
          {kpis.map((k, i) => (
            <motion.div key={k.label} initial={{ opacity: 0, y: 10 }} animate={{ opacity: 1, y: 0 }} transition={{ delay: i * 0.05 }}>
              <Card className="hover:shadow-md transition-shadow">
                <CardContent className="p-5">
                  <div className={cn("mb-3 flex h-10 w-10 items-center justify-center rounded-lg bg-gradient-to-br shadow-sm", k.color)}>
                    <k.icon className="h-5 w-5 text-white" />
                  </div>
                  <div className="text-2xl font-bold">
                    {isError ? "-" : isLoading ? <Loader2 className="h-5 w-5 animate-spin text-muted-foreground" /> : k.value}
                  </div>
                  <div className="text-sm text-muted-foreground">{k.label}</div>
                </CardContent>
              </Card>
            </motion.div>
          ))}
        </div>

        <div className="grid md:grid-cols-2 gap-4">
          {/* 入库状态饼图 */}
          <Card>
            <CardHeader>
              <CardTitle className="text-base">{t('monitor.ingestDist')}</CardTitle>
            </CardHeader>
            <CardContent>
              {isError ? (
                <div className="h-[240px] flex flex-col items-center justify-center gap-2 text-destructive text-sm">
                  {t('monitor.loadFailed')}
                  <Button variant="outline" size="sm" onClick={() => refetch()}><RotateCcw className="h-3.5 w-3.5 mr-1" />{t('monitor.retry')}</Button>
                </div>
              ) : jobData.length > 0 ? (
                <ResponsiveContainer width="100%" height={240}>
                  <PieChart>
                    <Pie data={jobData} dataKey="value" nameKey="name" cx="50%" cy="50%" outerRadius={80} label>
                      {jobData.map((_, i) => (
                        <Cell key={i} fill={JOB_COLORS[i % JOB_COLORS.length]} />
                      ))}
                    </Pie>
                    <Tooltip />
                    <Legend />
                  </PieChart>
                </ResponsiveContainer>
              ) : (
                <div className="h-[240px] flex items-center justify-center text-muted-foreground text-sm">
                  {isLoading ? <Loader2 className="h-5 w-5 animate-spin" /> : t('monitor.noJobs')}
                </div>
              )}
            </CardContent>
          </Card>

          {/* 依赖健康 */}
          <Card>
            <CardHeader>
              <CardTitle className="text-base flex items-center gap-2">
                <Server className="h-4 w-4" /> {t('monitor.health')}
              </CardTitle>
            </CardHeader>
            <CardContent className="space-y-3 pt-2">
              {isError ? (
                <div className="text-destructive text-sm">{t('monitor.loadFailed')}</div>
              ) : data?.dependencies &&
                Object.entries(data.dependencies).map(([name, status]) => (
                  <motion.div
                    key={name}
                    initial={{ opacity: 0 }}
                    animate={{ opacity: 1 }}
                    className="flex items-center justify-between py-2 border-b last:border-0"
                  >
                    <span className="font-medium uppercase text-sm tracking-wide">{name}</span>
                    <Badge variant={status === "ok" ? "success" : "destructive"} className="gap-1.5">
                      <span className={cn("h-2 w-2 rounded-full bg-white", status !== "ok" && "animate-pulse")} />
                      {status}
                    </Badge>
                  </motion.div>
                ))}
            </CardContent>
          </Card>
        </div>
      </div>
    </div>
  )
}
