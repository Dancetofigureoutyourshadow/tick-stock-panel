import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { FileText, RefreshCw } from 'lucide-react'
import { api, type NewsItem } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { cn } from '@/lib/cn'
import { NewsList } from './Page'

const KINDS = [
  { id: 'news', label: '个股新闻' },
  { id: 'research', label: '研报' },
  { id: 'announcements', label: '公司公告' },
  { id: 'industry', label: '所属行业新闻/研报' },
] as const
type Kind = (typeof KINDS)[number]['id']

export function StockNewsTab({ symbol, name }: { symbol: string; name: string | null }) {
  const [kind, setKind] = useState<Kind>('news')
  const query = useQuery({
    queryKey: QK.newsStock(symbol, kind, 1),
    queryFn: () => api.newsStock(symbol, kind, 1, 30),
    enabled: Boolean(symbol),
    staleTime: 60_000,
  })
  return (
    <div className="flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto px-1">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2 text-sm font-medium"><FileText className="h-4 w-4 text-accent" />{name || symbol} <span className="font-mono text-xs text-muted">{symbol}</span></div>
        <button type="button" onClick={() => void query.refetch()} className="inline-flex h-7 items-center gap-1 rounded border border-border px-2 text-[10px] text-secondary hover:text-foreground"><RefreshCw className={cn('h-3 w-3', query.isFetching && 'animate-spin')} />刷新</button>
      </div>
      <div className="flex flex-wrap gap-1 rounded-lg border border-border/60 bg-base/60 p-1">{KINDS.map(k => <button key={k.id} type="button" onClick={() => setKind(k.id)} className={cn('rounded px-2.5 py-1.5 text-[11px]', kind === k.id ? 'bg-accent/15 text-accent' : 'text-secondary hover:text-foreground')}>{k.label}</button>)}</div>
      {kind === 'industry' && query.data?.industry_name && <div className="rounded border border-violet-500/20 bg-violet-500/5 px-3 py-2 text-[11px] text-violet-400">所属行业：{query.data.industry_name}。以下为行业新闻和研报，不代表该公司自身公告。</div>}
      <NewsList data={query.data} loading={query.isFetching} error={query.error as Error | null} />
    </div>
  )
}

export function newsPreview(items: NewsItem[] | undefined) {
  return (items ?? []).slice(0, 3).map(item => item.title).join('；')
}
