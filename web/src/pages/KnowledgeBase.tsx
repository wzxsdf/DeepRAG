import { t, useLang } from "@/lib/i18n"
// 知识库页 - KB CRUD + 批量上传(逐文件进度条) + 文档列表/预览/删除
// 弹窗统一Radix Dialog(Esc关闭/焦点管理); hover按钮移动端常显; default库禁删守卫

import { useState, type DragEvent } from "react"
import { useQuery, useQueryClient } from "@tanstack/react-query"
import { motion } from "framer-motion"
import { toast } from "sonner"
import { Upload, FileText, Loader2, CheckCircle2, XCircle, Clock, ChevronDown, ChevronLeft, Plus, BookOpen, Eye, ExternalLink, X, Trash2, Pencil, AlertTriangle, RotateCcw } from "lucide-react"
import { docApi, sha256, type DocItem } from "@/api/documents"
import { kbApi, type KbItem } from "@/api/kb"
import { Button } from "@/components/ui/button"
import { Badge } from "@/components/ui/badge"
import { Card, CardContent } from "@/components/ui/card"
import { Input } from "@/components/ui/input"
import {
  Dialog, DialogContent, DialogHeader, DialogTitle, DialogDescription, DialogFooter,
} from "@/components/ui/dialog"
import { cn } from "@/lib/utils"

function StatusBadge({ status }: { status: string }) {
  const s = status.toUpperCase()
  if (["READY", "INDEXED", "DONE"].includes(s)) return <Badge variant="success" className="gap-1"><CheckCircle2 className="h-3 w-3" />{s}</Badge>
  if (["FAILED", "ERROR"].includes(s)) return <Badge variant="destructive" className="gap-1"><XCircle className="h-3 w-3" />{s}</Badge>
  if (["PENDING", "UPLOADED", "PARSING", "INDEXING"].includes(s)) return <Badge variant="warning" className="gap-1"><Clock className="h-3 w-3" />{s}</Badge>
  return <Badge variant="secondary">{s}</Badge>
}

// ponytail: 相对时间(3天前/2小时前)比绝对时间戳更友好
const timeAgo = (s: string) => {
  const diff = Date.now() - new Date(s).getTime()
  const m = Math.floor(diff / 60000), h = Math.floor(diff / 3600000), d = Math.floor(diff / 86400000)
  if (d > 0) return t('sidebar.daysAgo', { n: d })
  if (h > 0) return t('sidebar.hoursAgo', { n: h })
  if (m > 0) return t('sidebar.minutesAgo', { n: m })
  return t('time.justNow')
}

// ponytail: 文档图标按状态着色(成功绿/失败红/进行中橙), 一眼区分入库状态
const docIconColor = (status: string) => {
  const s = status.toUpperCase()
  if (["INDEXED", "READY", "DONE"].includes(s)) return "text-emerald-500"
  if (["FAILED", "ERROR"].includes(s)) return "text-red-500"
  return "text-amber-500"
}
const docIconBg = (status: string) => {
  const s = status.toUpperCase()
  if (["INDEXED", "READY", "DONE"].includes(s)) return "bg-emerald-500/10"
  if (["FAILED", "ERROR"].includes(s)) return "bg-red-500/10"
  return "bg-amber-500/10"
}

// 批量上传任务(逐文件顺序处理)
interface UploadTask {
  id: string
  name: string
  size: number
  progress: number // OSS PUT 阶段 0-100
  status: "uploading" | "confirming" | "done" | "error"
  error?: string
}

// ponytail: XHR替代fetch——onprogress拿上传进度; body仍用ArrayBuffer(不自动设Content-Type, 与presign签名一致)
function putWithProgress(url: string, body: ArrayBuffer, headers: Record<string, string>,
                         onProgress: (pct: number) => void): Promise<void> {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest()
    xhr.open("PUT", url)
    for (const [k, v] of Object.entries(headers || {})) xhr.setRequestHeader(k, v)
    xhr.upload.onprogress = (e) => {
      if (e.lengthComputable) onProgress(Math.round((e.loaded / e.total) * 100))
    }
    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300) resolve()
      else reject(new Error(t('kb.uploadFailed', { status: xhr.status })))
    }
    xhr.onerror = () => reject(new Error(t('kb.networkError')))
    xhr.send(body)
  })
}

export default function KnowledgeBase() {
  useLang();
  const qc = useQueryClient()
  const [selectedKb, setSelectedKb] = useState<string | null>(null)
  const [uploads, setUploads] = useState<UploadTask[]>([])
  const [dragging, setDragging] = useState(false)
  const [detail, setDetail] = useState<Record<string, any>>({})
  const [newKbName, setNewKbName] = useState("")
  const [creating, setCreating] = useState(false)
  const [previewUrl, setPreviewUrl] = useState<string | null>(null)
  const [renamingKb, setRenamingKb] = useState<KbItem | null>(null)
  const [deletingKb, setDeletingKb] = useState<KbItem | null>(null)
  const [renameInput, setRenameInput] = useState("")
  const [deleteInput, setDeleteInput] = useState("")
  const [deletingDoc, setDeletingDoc] = useState<DocItem | null>(null)

  const uploading = uploads.some((t) => t.status === "uploading" || t.status === "confirming")

  const { data: kbs } = useQuery({ queryKey: ["kbs"], queryFn: kbApi.list })
  const { data: docs, refetch } = useQuery({
    queryKey: ["docs", selectedKb],
    queryFn: () => docApi.list(selectedKb || undefined),
    enabled: !!selectedKb,
    refetchInterval: (q) => {
      const data = q.state.data as DocItem[] | undefined
      return data?.some((d) => ["PENDING", "PARSING", "INDEXING", "UPLOADED"].includes(d.status.toUpperCase())) ? 3000 : false
    },
  })

  const currentKb = kbs?.find((k) => k.id === selectedKb)

  const createKb = async () => {
    if (!newKbName.trim()) return
    setCreating(true)
    try {
      await kbApi.create(newKbName.trim())
      setNewKbName("")
      qc.invalidateQueries({ queryKey: ["kbs"] })
      toast.success(t('kb.created'))
    } catch {
      toast.error(t('kb.createFailed'))
    }
    setCreating(false)
  }

  const patchTask = (id: string, patch: Partial<UploadTask>) => {
    setUploads((list) => list.map((t) => (t.id === id ? { ...t, ...patch } : t)))
  }

  const removeTask = (id: string) => {
    setUploads((list) => list.filter((t) => t.id !== id))
  }

  // 批量上传: 逐文件顺序处理(presign→XHR PUT带进度→sha256→confirm)
  const handleFiles = async (files: FileList | File[]) => {
    if (!selectedKb) {
      toast.error(t('kb.selectFirst'))
      return
    }
    // WP-01: 公共库只读, 上传入口禁用(后端403兜底)
    if (currentKb && !currentKb.can_write) {
      toast.error(t('kb.publicReadonly'))
      return
    }
    const list = Array.from(files).filter((f) => /\.pdf$/i.test(f.name) || f.type === "application/pdf")
    if (list.length === 0) {
      toast.error(t('kb.pdfOnly'))
      return
    }
    const tasks: UploadTask[] = list.map((f, i) => ({
      id: `${Date.now()}-${i}-${f.name}`,
      name: f.name,
      size: f.size,
      progress: 0,
      status: "uploading",
    }))
    setUploads((prev) => [...prev, ...tasks])
    for (let i = 0; i < list.length; i++) {
      const file = list[i]
      const task = tasks[i]
      try {
        // WP-02: presign绑定kb+用户(票据), confirm凭upload_id(服务端校验对象实际大小/SHA/PDF魔数)
        const presign = await docApi.presign(file.name, file.size, selectedKb)
        await putWithProgress(presign.upload_url, await file.arrayBuffer(), presign.headers,
          (pct) => patchTask(task.id, { progress: pct }))
        patchTask(task.id, { status: "confirming" })
        const hash = await sha256(file)
        await docApi.confirm({ upload_id: presign.upload_id, sha256: hash })
        patchTask(task.id, { status: "done", progress: 100 })
        qc.invalidateQueries({ queryKey: ["docs", selectedKb] })
        qc.invalidateQueries({ queryKey: ["kbs"] })
      } catch (err) {
        patchTask(task.id, { status: "error", error: (err as Error).message })
      }
    }
  }

  const onDrop = (e: DragEvent) => {
    e.preventDefault()
    setDragging(false)
    if (e.dataTransfer.files.length) handleFiles(e.dataTransfer.files)
  }

  const toggleDetail = async (id: string) => {
    if (detail[id]) {
      setDetail((d) => ({ ...d, [id]: null }))
      return
    }
    try {
      setDetail((d) => ({ ...d, [id]: "loading" }))
      const r = await docApi.get(id)
      setDetail((d) => ({ ...d, [id]: r }))
    } catch {
      setDetail((d) => ({ ...d, [id]: null }))
    }
  }

  const openPreview = async (id: string) => {
    try {
      const { url } = await docApi.preview(id)
      setPreviewUrl(url)
    } catch {
      toast.error(t('kb.previewFailed'))
    }
  }

  const doRename = async () => {
    if (!renamingKb || !renameInput.trim()) return
    try {
      await kbApi.rename(renamingKb.id, renameInput.trim())
      qc.invalidateQueries({ queryKey: ["kbs"] })
      setRenamingKb(null)
      toast.success(t('kb.renamed'))
    } catch {
      toast.error(t('kb.renameFailed'))
    }
  }

  const doDelete = async () => {
    // ponytail: 输入名匹配才删(企业级防误删); 调后端DELETE级联清理Qdrant/OSS/MySQL
    if (!deletingKb || deleteInput !== deletingKb.name) return
    try {
      await kbApi.remove(deletingKb.id)
      qc.invalidateQueries({ queryKey: ["kbs"] })
      qc.invalidateQueries({ queryKey: ["docs"] })
      setDeletingKb(null)
      toast.success(t('kb.deleted'))
    } catch {
      toast.error(t('common.deleteFailed'))
    }
  }

  const doDeleteDoc = async () => {
    // ponytail: 删单个文档(后端DELETE级联清Qdrant/OSS/MySQL子表); 确认弹窗触发
    if (!deletingDoc) return
    try {
      await docApi.remove(deletingDoc.id)
      qc.invalidateQueries({ queryKey: ["docs", selectedKb] })
      qc.invalidateQueries({ queryKey: ["kbs"] })
      setDeletingDoc(null)
      toast.success(t('kb.docDeleted'))
    } catch {
      toast.error(t('common.deleteFailed'))
    }
  }

  // WP-03: 失败任务手动重试(后端把FAILED job重置PENDING, worker重新认领)
  const doRetryDoc = async (id: string) => {
    try {
      await docApi.retry(id)
      toast.success(t('kb.retryStarted'))
      qc.invalidateQueries({ queryKey: ["docs", selectedKb] })
    } catch {
      toast.error(t('kb.retryFailed'))
    }
  }

  // hover管理按钮类: 触屏无hover → 移动端常显
  const hoverBtn = "opacity-100 md:opacity-0 md:group-hover:opacity-100 transition-all"

  return (
    <div className="h-full overflow-auto p-4 md:p-6">
      <div className="max-w-5xl mx-auto">
        <button
          onClick={() => setSelectedKb(null)}
          className={cn("flex items-center gap-1 text-sm text-muted-foreground hover:text-foreground mb-4", !selectedKb && "invisible")}
        >
          <ChevronLeft className="h-4 w-4" /> {t('kb.backToList')}
        </button>
        <motion.div initial={{ opacity: 0, y: 8 }} animate={{ opacity: 1, y: 0 }} className="mb-6">
          <h1 className="text-2xl font-bold flex items-center gap-2">
            <BookOpen className="h-6 w-6 text-indigo-500" />
            {currentKb?.name || t('common.kb')}
          </h1>
          <p className="text-muted-foreground text-sm mt-1">
            {selectedKb ? t('kb.uploadHint') : t('kb.uploadHint2')}
          </p>
        </motion.div>

        {!selectedKb ? (
          /* ---- KB 列表视图 ---- */
          <>
            <Card className="mb-6">
              <CardContent className="p-4 flex gap-2">
                <Input
                  value={newKbName}
                  onChange={(e) => setNewKbName(e.target.value)}
                  placeholder={t('kb.namePlaceholder')}
                  onKeyDown={(e) => e.key === "Enter" && !e.nativeEvent.isComposing && createKb()}
                />
                <Button variant="gradient" onClick={createKb} disabled={creating || !newKbName.trim()}>
                  {creating ? <Loader2 className="h-4 w-4 animate-spin" /> : <Plus className="h-4 w-4" />} {t('kb.create')}
                </Button>
              </CardContent>
            </Card>
            <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
              {kbs?.map((kb, i) => (
                <motion.div key={kb.id} initial={{ opacity: 0, y: 8 }} animate={{ opacity: 1, y: 0 }} transition={{ delay: i * 0.04 }}>
                  <Card className="group hover:shadow-lg hover:border-primary/40 hover:-translate-y-1 transition-all cursor-pointer h-full overflow-hidden" onClick={() => setSelectedKb(kb.id)}>
                    {/* ponytail: 顶部渐变条, 悬停加亮, 卡片层次感 */}
                    <div className="h-1 bg-gradient-to-r from-indigo-500 to-violet-500 opacity-50 group-hover:opacity-100 transition-opacity" />
                    <CardContent className="p-5">
                      <div className="flex items-start justify-between mb-3">
                        <div className="flex h-11 w-11 items-center justify-center rounded-xl bg-gradient-to-br from-indigo-500 to-violet-500 shadow-sm shadow-indigo-500/20">
                          <BookOpen className="h-5 w-5 text-white" />
                        </div>
                        <div className="flex items-center gap-0.5">
                          <Badge variant="secondary" className="mr-1">{t('chat.docCount', { n: kb.doc_count })}</Badge>
                          {/* ponytail: 管理按钮默认隐藏, group-hover显(移动端常显); stopPropagation防触发进入 */}
                          {/* WP-01: 公共库只读(can_write=false), 改名/删除按钮不渲染(后端403是安全边界) */}
                          {kb.can_write && (
                            <button
                              onClick={(e) => { e.stopPropagation(); setRenamingKb(kb); setRenameInput(kb.name) }}
                              className={cn("p-1.5 rounded-md hover:bg-accent text-muted-foreground hover:text-foreground", hoverBtn)}
                              title={t('common.rename')}
                            ><Pencil className="h-3.5 w-3.5" /></button>
                          )}
                          {kb.can_write && (
                            <button
                              onClick={(e) => { e.stopPropagation(); setDeletingKb(kb); setDeleteInput("") }}
                              className={cn("p-1.5 rounded-md hover:bg-destructive/10 text-muted-foreground hover:text-destructive", hoverBtn)}
                              title={t('common.delete')}
                            ><Trash2 className="h-3.5 w-3.5" /></button>
                          )}
                        </div>
                      </div>
                      <div className="font-semibold truncate">{kb.name}</div>
                      <div className="text-xs text-muted-foreground mt-1 flex items-center gap-1">
                        <Clock className="h-3 w-3" />{timeAgo(kb.created_at)}
                      </div>
                    </CardContent>
                  </Card>
                </motion.div>
              ))}
              {kbs && kbs.length === 0 && (
                <div className="col-span-full text-center py-16 flex flex-col items-center gap-3">
                  <div className="flex h-14 w-14 items-center justify-center rounded-2xl bg-accent">
                    <BookOpen className="h-7 w-7 text-muted-foreground" />
                  </div>
                  <div className="text-sm text-muted-foreground">{t('kb.empty')}</div>
                </div>
              )}
            </div>
          </>
        ) : (
          /* ---- KB 详情视图 ---- */
          <>
            {/* WP-01: 公共库只读 — 上传区替换为引导提示(先建私有库), 不留403死路 */}
            {currentKb && !currentKb.can_write ? (
              <Card className="mb-6 border-dashed">
                <CardContent className="flex flex-col items-center justify-center py-10 text-center">
                  <div className="mb-3 flex h-14 w-14 items-center justify-center rounded-xl bg-muted">
                    <BookOpen className="h-7 w-7 text-muted-foreground" />
                  </div>
                  <div className="font-medium">{currentKb.name}</div>
                  <div className="text-xs text-muted-foreground mt-1">{t('kb.publicReadonly')}</div>
                </CardContent>
              </Card>
            ) : (
            <label
              onDragOver={(e) => { e.preventDefault(); setDragging(true) }}
              onDragLeave={() => setDragging(false)}
              onDrop={onDrop}
              className={cn("block mb-6 cursor-pointer", uploading && "pointer-events-none")}
            >
              <Card className={cn("border-2 border-dashed transition-colors", dragging ? "border-primary bg-primary/5" : "border-border")}>
                <CardContent className="flex flex-col items-center justify-center py-10 text-center">
                  <motion.div animate={dragging ? { scale: 1.1 } : { scale: 1 }} className="mb-3 flex h-14 w-14 items-center justify-center rounded-xl bg-gradient-to-br from-indigo-500 to-violet-500 shadow-md">
                    {uploading ? <Loader2 className="h-7 w-7 text-white animate-spin" /> : <Upload className="h-7 w-7 text-white" />}
                  </motion.div>
                  <div className="font-medium">{uploading ? t('kb.uploading') : dragging ? t('kb.dropToUpload') : t('kb.dropHint')}</div>
                  <div className="text-xs text-muted-foreground mt-1">{t('kb.uploadNote')}</div>
                  <input type="file" accept=".pdf,application/pdf" multiple className="hidden"
                    onChange={(e) => { if (e.target.files?.length) handleFiles(e.target.files); e.target.value = "" }} />
                </CardContent>
              </Card>
            </label>
            )}

            {/* 上传任务队列(批量/进度) */}
            {uploads.length > 0 && (
              <div className="mb-6 space-y-1.5">
                {uploads.map((task) => (
                  <div key={task.id} className="flex items-center gap-3 rounded-lg border border-border/60 bg-muted/30 px-3 py-2">
                    <FileText className={cn("h-4 w-4 shrink-0", task.status === "error" ? "text-destructive" : task.status === "done" ? "text-emerald-500" : "text-amber-500")} />
                    <div className="min-w-0 flex-1">
                      <div className="flex items-center justify-between gap-2">
                        <span className="truncate text-sm text-foreground/85">{task.name}</span>
                        <span className="shrink-0 text-[11px] text-muted-foreground">
                          {task.status === "uploading" && `${task.progress}%`}
                          {task.status === "confirming" && t('kb.confirming')}
                          {task.status === "done" && t('kb.doneIngesting')}
                          {task.status === "error" && (task.error || t('common.failed'))}
                        </span>
                      </div>
                      {(task.status === "uploading" || task.status === "confirming") && (
                        <div className="mt-1 h-1 overflow-hidden rounded-full bg-muted">
                          <div
                            className="h-full rounded-full bg-gradient-to-r from-indigo-500 to-violet-500 transition-[width]"
                            style={{ width: task.status === "confirming" ? "100%" : `${task.progress}%`, opacity: task.status === "confirming" ? 0.4 : 1 }}
                          />
                        </div>
                      )}
                    </div>
                    {(task.status === "done" || task.status === "error") && (
                      <button onClick={() => removeTask(task.id)} className="shrink-0 rounded p-1 text-muted-foreground/60 hover:bg-accent hover:text-foreground" title={t('common.remove')}>
                        <X className="h-3.5 w-3.5" />
                      </button>
                    )}
                  </div>
                ))}
              </div>
            )}

            <Card>
              <CardContent className="p-0">
                <div className="flex items-center justify-between p-4 border-b">
                  <div className="font-semibold">{t('kb.docsTitle', { n: docs?.length || 0 })}</div>
                  <Button variant="ghost" size="sm" onClick={() => refetch()}>
                    <Loader2 className="h-4 w-4 mr-1" /> {t('kb.refresh')}
                  </Button>
                </div>
                <div className="divide-y">
                  {docs?.length === 0 && (
                    <div className="p-12 text-center text-muted-foreground text-sm flex flex-col items-center gap-2">
                      <FileText className="h-8 w-8 opacity-40" />
                      {t('kb.noDocs')}
                    </div>
                  )}
                  {docs?.map((d, i) => (
                    <div key={d.id}>
                      <motion.div
                        initial={{ opacity: 0 }}
                        animate={{ opacity: 1 }}
                        transition={{ delay: i * 0.03 }}
                        onClick={() => toggleDetail(d.id)}
                        className="group flex items-center gap-3 p-4 hover:bg-accent/50 transition-colors cursor-pointer"
                      >
                        <div className={cn("flex h-9 w-9 items-center justify-center rounded-md shrink-0", docIconBg(d.status))}>
                          <FileText className={cn("h-4 w-4", docIconColor(d.status))} />
                        </div>
                        <div className="flex-1 min-w-0">
                          <div className="font-medium truncate">{d.title}</div>
                          <div className="text-xs text-muted-foreground flex items-center gap-1">
                            <Clock className="h-3 w-3" />{timeAgo(d.created_at)}
                          </div>
                        </div>
                        <StatusBadge status={d.status} />
                        {/* WP-03: 失败任务可手动重试(owner可写库), 后端重置job为PENDING由worker重新认领 */}
                        {["FAILED", "ERROR"].includes(d.status.toUpperCase()) && currentKb?.can_write && (
                          <Button
                            variant="ghost"
                            size="sm"
                            onClick={(e) => { e.stopPropagation(); doRetryDoc(d.id) }}
                            className={hoverBtn}
                          >
                            <RotateCcw className="h-3.5 w-3.5" /> {t('kb.retry')}
                          </Button>
                        )}
                        <Button
                          variant="ghost"
                          size="sm"
                          onClick={(e) => { e.stopPropagation(); openPreview(d.id) }}
                          className={hoverBtn}
                        >
                          <Eye className="h-3.5 w-3.5" /> {t('kb.preview')}
                        </Button>
                        {/* ponytail: 文档删除(hover显/移动端常显, stopPropagation), 调DELETE级联清Qdrant/OSS/MySQL */}
                        {/* WP-01: 公共库只读, 文档删除按钮不渲染 */}
                        {currentKb?.can_write && (
                          <button
                            onClick={(e) => { e.stopPropagation(); setDeletingDoc(d) }}
                            className={cn("p-1.5 rounded-md hover:bg-destructive/10 text-muted-foreground hover:text-destructive", hoverBtn)}
                            title={t('kb.deleteDoc')}
                          ><Trash2 className="h-3.5 w-3.5" /></button>
                        )}
                        <ChevronDown className={cn("h-4 w-4 text-muted-foreground transition-transform shrink-0", detail[d.id] && "rotate-180")} />
                      </motion.div>
                      {detail[d.id] && detail[d.id] !== "loading" && (
                        <div className="px-4 pb-4 pl-16 text-xs space-y-1">
                          <div className="text-muted-foreground">{t('kb.stage')} <span className="font-mono">{detail[d.id].stage || "-"}</span></div>
                          <div className="text-muted-foreground">{t('kb.version')} <span className="font-mono">{detail[d.id].version_id?.slice(0, 8) || "-"}</span></div>
                          {detail[d.id].error_msg && (
                            <div className="text-destructive break-all">{t('kb.error', { message: detail[d.id].error_msg })}</div>
                          )}
                        </div>
                      )}
                    </div>
                  ))}
                </div>
              </CardContent>
            </Card>
          </>
        )}
      </div>

      {/* 文档预览弹窗(Radix: Esc关闭/焦点管理) */}
      <Dialog open={!!previewUrl} onOpenChange={(v) => !v && setPreviewUrl(null)}>
        <DialogContent hideClose className="max-w-4xl h-[85dvh] gap-0 p-0 flex flex-col overflow-hidden">
          <div className="flex items-center justify-between p-3 border-b shrink-0">
            <span className="font-medium flex items-center gap-2"><FileText className="h-4 w-4" /> {t('kb.docPreview')}</span>
            <div className="flex items-center gap-1">
              <Button variant="ghost" size="sm" onClick={() => previewUrl && window.open(previewUrl, "_blank")}>
                <ExternalLink className="h-3.5 w-3.5" /> {t('kb.openNewTab')}
              </Button>
              <Button variant="ghost" size="icon" onClick={() => setPreviewUrl(null)}>
                <X className="h-4 w-4" />
              </Button>
            </div>
          </div>
          <iframe src={previewUrl || undefined} className="flex-1 w-full" title={t('kb.docPreview')} />
        </DialogContent>
      </Dialog>

      {/* 重命名弹窗 */}
      <Dialog open={!!renamingKb} onOpenChange={(v) => !v && setRenamingKb(null)}>
        <DialogContent className="max-w-sm">
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2"><Pencil className="h-4 w-4" /> {t('kb.renameTitle')}</DialogTitle>
          </DialogHeader>
          <Input value={renameInput} onChange={(e) => setRenameInput(e.target.value)}
            onKeyDown={(e) => e.key === "Enter" && !e.nativeEvent.isComposing && doRename()} autoFocus />
          <DialogFooter>
            <Button variant="ghost" size="sm" onClick={() => setRenamingKb(null)}>{t('common.cancel')}</Button>
            <Button variant="gradient" size="sm" onClick={doRename} disabled={!renameInput.trim() || renameInput === renamingKb?.name}>{t('common.save')}</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* 删除知识库确认(输入名二次确认, 企业级防误删) */}
      <Dialog open={!!deletingKb} onOpenChange={(v) => !v && setDeletingKb(null)}>
        <DialogContent className="max-w-sm">
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2 text-destructive"><AlertTriangle className="h-4 w-4" /> {t('kb.deleteTitle')}</DialogTitle>
            <DialogDescription>
              {t('kb.deleteKbBody', { name: deletingKb?.name ?? '', n: deletingKb?.doc_count ?? 0 })}
              <b className="text-foreground">{t('common.irreversible')}</b>{t('kb.deleteKbTail')}
            </DialogDescription>
          </DialogHeader>
          <div>
            <p className="text-xs text-muted-foreground mb-1">{t('kb.confirmName')}</p>
            <Input value={deleteInput} onChange={(e) => setDeleteInput(e.target.value)} placeholder={deletingKb?.name} autoFocus />
          </div>
          <DialogFooter>
            <Button variant="ghost" size="sm" onClick={() => setDeletingKb(null)}>{t('common.cancel')}</Button>
            <Button variant="destructive" size="sm" onClick={doDelete} disabled={deleteInput !== deletingKb?.name}>
              <Trash2 className="h-3.5 w-3.5" /> {t('kb.confirmDelete')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* 文档删除确认 */}
      <Dialog open={!!deletingDoc} onOpenChange={(v) => !v && setDeletingDoc(null)}>
        <DialogContent className="max-w-sm">
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2 text-destructive"><AlertTriangle className="h-4 w-4" /> {t('kb.deleteDoc')}</DialogTitle>
            <DialogDescription>
              {t('kb.deleteDocBody', { title: deletingDoc?.title ?? '' })}
              <b className="text-foreground">{t('common.irreversible')}</b>
              {t('kb.deleteDocTail')}
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button variant="ghost" size="sm" onClick={() => setDeletingDoc(null)}>{t('common.cancel')}</Button>
            <Button variant="destructive" size="sm" onClick={doDeleteDoc}>
              <Trash2 className="h-3.5 w-3.5" /> {t('kb.confirmDelete')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  )
}
