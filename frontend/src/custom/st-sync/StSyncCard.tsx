import { useState } from 'react'
import { useMutation } from '@tanstack/react-query'
import { CalendarClock, Loader2, Play } from 'lucide-react'
import { api } from '@/lib/api'
import type { FrontendSlotContextMap } from '@/extensions/types'

type Props = FrontendSlotContextMap['data.cards']

/** 巨潮 ST 历史同步卡片；通过 data.cards 插槽挂入数据画像网格。 */
export function StSyncCard({ disabled, onStarted }: Props) {
  const [start, setStart] = useState('')
  const [end, setEnd] = useState('')
  const sync = useMutation({
    mutationFn: () => api.pipelineStRun({ start_date: start || undefined, end_date: end || undefined }),
    onSuccess: result => onStarted(result.job_id),
  })

  return (
    <div className="rounded-card border border-border bg-surface flex h-full min-h-[224px] flex-col transition-all duration-300">
      <div className="flex items-center justify-between px-4 pt-4 pb-2">
        <h3 className="text-sm font-medium text-foreground">ST 历史</h3>
        <span className="text-[10px] font-medium text-accent/80 bg-accent/8 rounded px-1.5 py-px">插件</span>
      </div>
      <div className="px-4 pb-2 text-[10px] text-muted">巨潮简称变更 · 增量同步</div>
      <div className="px-4 pb-3 text-[11px] leading-relaxed text-secondary">
        日期留空时按上次成功日期增量同步，保留已有 ST 历史；首次只查询当天。指定日期用于补同步。
      </div>
      <div className="mt-auto space-y-3 border-t border-border px-4 py-3">
        <div className="grid grid-cols-2 gap-2 text-[10px]">
          <label className="flex min-w-0 flex-col gap-1 text-muted">
            开始日期
            <input
              aria-label="ST 开始日期"
              type="date"
              value={start}
              onChange={event => setStart(event.target.value)}
              className="min-w-0 rounded border border-border bg-base px-2 py-1.5 text-[11px] text-foreground"
            />
          </label>
          <label className="flex min-w-0 flex-col gap-1 text-muted">
            结束日期
            <input
              aria-label="ST 结束日期"
              type="date"
              value={end}
              onChange={event => setEnd(event.target.value)}
              className="min-w-0 rounded border border-border bg-base px-2 py-1.5 text-[11px] text-foreground"
            />
          </label>
        </div>
        <button
          disabled={disabled || sync.isPending}
          onClick={() => sync.mutate()}
          className="inline-flex w-full items-center justify-center gap-1.5 rounded-btn border border-border px-3 py-1.5 text-xs text-secondary transition-colors hover:bg-elevated hover:text-foreground disabled:cursor-not-allowed disabled:opacity-40"
        >
          {sync.isPending ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Play className="h-3.5 w-3.5" />}
          {sync.isPending ? '提交中…' : '增量同步 ST 历史'}
        </button>
        {sync.error && <p role="alert" className="flex items-start gap-1 text-[10px] text-danger"><CalendarClock className="mt-0.5 h-3 w-3 shrink-0" />{sync.error.message}</p>}
      </div>
    </div>
  )
}
