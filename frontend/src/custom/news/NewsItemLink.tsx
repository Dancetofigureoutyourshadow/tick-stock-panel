import { useId, useState } from 'react'
import { createPortal } from 'react-dom'
import { useQuery } from '@tanstack/react-query'
import { ExternalLink, FileText, X } from 'lucide-react'
import { Modal } from '@/components/Modal'
import { api, type NewsItem } from '@/lib/api'
import { QK } from '@/lib/queryKeys'

function articleUrl(value: string | null | undefined) {
  if (!value?.trim()) return null
  try {
    const url = new URL(value.trim())
    return url.protocol === 'http:' || url.protocol === 'https:' ? url.href : null
  } catch {
    return null
  }
}

/** Lazily fetches a detail body only after the reader opens it. */
function LocalNewsBody({ item }: { item: NewsItem }) {
  return <>
    <p className="mt-4 whitespace-pre-wrap break-words text-sm leading-7 text-secondary">{item.summary?.trim() || '暂无摘要'}</p>
    <p className="mt-4 text-xs leading-5 text-muted">暂无原文链接，仅展示资讯摘要。</p>
  </>
}

function RemoteNewsBody({ item }: { item: NewsItem }) {
  const detail = useQuery({
    queryKey: QK.newsDetail(item.detail_type!, item.detail_id!, item.detail_table),
    queryFn: () => api.newsDetail(item.detail_type!, item.detail_id!, item.detail_table),
    retry: false,
    staleTime: 300_000,
  })
  const detailUrl = articleUrl(detail.data?.url)
  return <>
    {detail.isFetching && <p className="mt-4 text-xs text-muted">正在读取资讯正文…</p>}
    <p className="mt-4 whitespace-pre-wrap break-words text-sm leading-7 text-secondary">{detail.data?.body?.trim() || item.summary?.trim() || '暂无摘要'}</p>
    {detailUrl ? <a href={detailUrl} target="_blank" rel="noopener noreferrer" className="mt-4 inline-flex items-center gap-1 text-xs text-accent hover:underline">打开原文<ExternalLink className="h-3 w-3" /></a> : <p className="mt-4 text-xs leading-5 text-muted">暂无原文链接，仅展示资讯摘要。</p>}
  </>
}

export function NewsItemLink({ item }: { item: NewsItem }) {
  const [open, setOpen] = useState(false)
  const titleId = useId()
  const url = articleUrl(item.url)
  const linkClass = 'inline-flex items-start gap-1 text-left hover:text-accent focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent'

  if (url) {
    return <a href={url} target="_blank" rel="noopener noreferrer" className={linkClass}>{item.title}<ExternalLink className="mt-1 h-3 w-3 shrink-0" /></a>
  }

  return <>
    <button type="button" aria-haspopup="dialog" aria-expanded={open} onClick={() => setOpen(true)} className={linkClass}>
      {item.title}<FileText aria-hidden="true" className="mt-1 h-3 w-3 shrink-0" />
    </button>
    {open && createPortal(
      // Stock details listen on document for left/right arrows; keep navigation inside this layer.
      <div onKeyDown={event => { if (event.key === 'ArrowLeft' || event.key === 'ArrowRight') event.stopPropagation() }}>
        <Modal labelledBy={titleId} onClose={() => setOpen(false)}
          panelClassName="flex max-h-[85dvh] w-[92vw] max-w-2xl flex-col overflow-hidden rounded-dialog border border-border bg-surface shadow-xl">
          <div className="flex shrink-0 items-start justify-between gap-3 border-b border-border px-4 py-3">
            <h2 id={titleId} className="min-w-0 break-words text-sm font-medium leading-6 text-foreground">{item.title}</h2>
            <button type="button" aria-label="关闭资讯详情" onClick={() => setOpen(false)} className="shrink-0 rounded-btn p-1 text-muted hover:bg-elevated hover:text-foreground"><X className="h-4 w-4" /></button>
          </div>
          <div className="min-h-0 overflow-y-auto p-4">
            <div className="flex flex-wrap gap-x-3 gap-y-1 text-[11px] text-muted">
              <span>{item.source || '未知来源'}</span>
              <span>{item.published_at ? item.published_at.replace('T', ' ').slice(0, 16) : '时间未知'}</span>
              {item.symbol && <span className="font-mono">{item.symbol}</span>}
              {item.sector && <span>{item.sector}</span>}
            </div>
            {item.detail_type && item.detail_id
              ? <RemoteNewsBody item={item} />
              : <LocalNewsBody item={item} />}
          </div>
        </Modal>
      </div>, document.body,
    )}
  </>
}
