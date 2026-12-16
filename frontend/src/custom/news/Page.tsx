import { useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { AlertTriangle, ChevronRight, Newspaper, RefreshCw, Search, SlidersHorizontal } from 'lucide-react'
import { api, type NewsItem, type NewsListResponse, type NewsQueryRequest } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { PageHeader } from '@/components/PageHeader'
import { cn } from '@/lib/cn'
import { NewsItemLink } from './NewsItemLink'

const TABS = [
  { id: 'brief', label: '重要' },
  { id: 'policy', label: '政策' },
  { id: 'latest', label: '最新' },
  { id: 'channels', label: '频道' },
] as const
type Tab = (typeof TABS)[number]['id']

const TIER_LABELS: Record<string, string> = {
  policy: '政策', macro: '宏观', market: '市场', industry: '行业', company: '公司', other: '其他',
}
const TIER_CLASSES: Record<string, string> = {
  policy: 'bg-danger/10 text-danger border-danger/20',
  macro: 'bg-amber-500/10 text-amber-500 border-amber-500/20',
  market: 'bg-cyan-500/10 text-cyan-500 border-cyan-500/20',
  industry: 'bg-violet-500/10 text-violet-400 border-violet-500/20',
  company: 'bg-sky-500/10 text-sky-400 border-sky-500/20',
  other: 'bg-elevated text-muted border-border',
}

function formatTime(value: string | null | undefined) {
  if (!value) return '时间未知'
  return value.replace('T', ' ').slice(0, 16)
}

export function NewsList({ data, loading, error }: { data?: NewsListResponse; loading?: boolean; error?: Error | null }) {
  if (loading && !data) {
    return <div className="shrink-0 space-y-3">{[1, 2, 3, 4].map(i => <div key={i} className="h-28 animate-pulse rounded-card border border-border bg-surface/60" />)}</div>
  }
  if (error) {
    return <div className="flex shrink-0 items-start gap-3 rounded-card border border-danger/20 bg-danger/5 p-4 text-xs text-danger"><AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" /><div><div className="font-medium">资讯源暂不可用</div><div className="mt-1 text-muted">{error.message}</div><div className="mt-2 text-muted">请检查 eltdx 安装、网络或稍后重试；新闻故障不会影响行情和回测。</div></div></div>
  }
  const items = data?.items ?? []
  const displayedItems: NewsItem[] = []
  const seenIds = new Set<string>()
  const seenHeadlines = new Set<string>()
  for (const item of items) {
    const id = String(item.id || '').trim()
    const headline = item.title.normalize('NFKC').replace(/[\s\p{P}]+/gu, '').toLowerCase()
    const day = item.published_at?.slice(0, 10) ?? ''
    const headlineKey = headline ? `${headline}:${day}` : ''
    if ((id && seenIds.has(id)) || (headlineKey && seenHeadlines.has(headlineKey))) continue
    if (id) seenIds.add(id)
    if (headlineKey) seenHeadlines.add(headlineKey)
    displayedItems.push(item)
  }
  if (!displayedItems.length) return <div className="shrink-0 rounded-card border border-dashed border-border bg-surface/40 px-4 py-12 text-center text-xs text-muted">当前时间窗暂无新闻数据，试试扩大时间范围或更换查询条件。</div>
  return (
    <div className="shrink-0 space-y-2">
      {displayedItems.map(item => <NewsCard key={`${item.id}-${item.rank ?? ''}`} item={item} />)}
    </div>
  )
}

function NewsCard({ item }: { item: NewsItem }) {
  const tier = item.importance_tier ?? 'other'
  const reasons = item.rank_reasons ?? []
  return (
    <article className="rounded-card border border-border bg-surface/70 p-4 transition-colors hover:border-accent/30">
      <div className="flex items-start gap-3">
        {item.rank != null && <div className="flex h-8 w-8 shrink-0 flex-col items-center justify-center rounded bg-accent/10 text-xs font-semibold text-accent"><span>#{item.rank}</span>{item.final_score != null && <span className="mt-0.5 text-[8px] font-normal">{item.final_score.toFixed(0)}</span>}</div>}
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <span className={cn('rounded border px-1.5 py-0.5 text-[10px]', TIER_CLASSES[tier] ?? TIER_CLASSES.other)}>{TIER_LABELS[tier] ?? tier}</span>
            {item.channel != null && <span className="text-[10px] text-muted">频道 {item.channel}</span>}
            {item.symbol && <span className="font-mono text-[10px] text-muted">{item.symbol}</span>}
            {item.sector && <span className="max-w-48 truncate text-[10px] text-violet-400">{item.sector}</span>}
          </div>
          <h3 className="mt-2 text-sm font-medium leading-6 text-foreground"><NewsItemLink item={item} /></h3>
          {item.summary && <p className="mt-1.5 line-clamp-2 text-xs leading-5 text-secondary">{item.summary}</p>}
          <div className="mt-3 flex flex-wrap items-center gap-x-3 gap-y-1 text-[10px] text-muted">
            <span>{item.source || '未知来源'}</span><span>{formatTime(item.published_at)}</span>
            {reasons.length > 0 && <span className="text-accent/80">{reasons.join(' · ')}</span>}
          </div>
        </div>
      </div>
    </article>
  )
}

function ResolvedInfo({ data }: { data?: NewsListResponse }) {
  const resolved = data?.resolved as { theme?: string; related_keywords?: string[]; seed_symbols?: string[]; sectors?: { name: string }[] } | undefined
  if (!resolved) return null
  return <div className="rounded-card border border-accent/20 bg-accent/5 px-4 py-3 text-xs"><div className="font-medium text-accent">已解析查询：{resolved.theme || '定向新闻'}</div><div className="mt-1 flex flex-wrap gap-1.5 text-muted">{(resolved.sectors ?? []).map(s => <span key={s.name} className="rounded bg-surface px-1.5 py-0.5">{s.name}</span>)}{(resolved.related_keywords ?? []).slice(0, 12).map(k => <span key={k} className="rounded bg-surface px-1.5 py-0.5">{k}</span>)}</div>{resolved.seed_symbols?.length ? <div className="mt-1 text-[10px] text-muted">代表股：{resolved.seed_symbols.join('、')}</div> : null}</div>
}

export function NewsPage() {
  const [tab, setTab] = useState<Tab>('brief')
  const [hours, setHours] = useState(24)
  const [page, setPage] = useState(1)
  const [channel, setChannel] = useState(201)
  const [input, setInput] = useState('')
  const [search, setSearch] = useState<NewsQueryRequest | null>(null)
  const status = useQuery({ queryKey: QK.newsStatus, queryFn: api.newsStatus, staleTime: 60_000 })
  const channels = useQuery({ queryKey: QK.newsChannels, queryFn: api.newsChannels, staleTime: 300_000, enabled: tab === 'channels' })
  const brief = useQuery({ queryKey: QK.newsBrief(hours, 30), queryFn: () => api.newsBrief(hours, 30), enabled: tab === 'brief' && !search })
  const policy = useQuery({ queryKey: QK.newsPolicy(30), queryFn: () => api.newsPolicy(30), enabled: tab === 'policy' && !search })
  const latest = useQuery({ queryKey: QK.newsHome(3, page), queryFn: () => api.newsHome(3, page), enabled: tab === 'latest' && !search })
  const channelQuery = useQuery({ queryKey: QK.newsChannel(channel, page, ''), queryFn: () => api.newsChannel(channel, page), enabled: tab === 'channels' && !search })
  const searchQuery = useQuery({ queryKey: search ? QK.newsQuery(search as Record<string, unknown>) : ['news-query-empty'], queryFn: () => api.newsQuery(search!), enabled: Boolean(search) })
  const current = search ? searchQuery : tab === 'brief' ? brief : tab === 'policy' ? policy : tab === 'latest' ? latest : channelQuery
  const data = current.data as NewsListResponse | undefined
  const loading = current.isFetching
  const error = current.error as Error | null
  const currentChannels = useMemo(() => channels.data?.items ?? [], [channels.data])
  const submitSearch = () => {
    const query = input.trim()
    if (!query) { setSearch(null); return }
    setSearch({ query, scope: 'auto', window_hours: hours, limit: 30 })
  }
  return (
    <div className="mx-auto flex h-full min-h-0 w-full max-w-6xl flex-col gap-4 overflow-y-auto px-5 pb-6 pt-4">
      <div className="shrink-0"><PageHeader title="资讯中心" subtitle="市场要闻 · 政策宏观 · 行业板块 · 个股新闻与公告" right={<button type="button" onClick={() => void current.refetch()} className="inline-flex h-8 items-center gap-1.5 rounded-btn border border-border px-3 text-xs text-secondary hover:text-foreground"><RefreshCw className={cn('h-3.5 w-3.5', loading && 'animate-spin')} />刷新</button>} /></div>
      {status.data && !status.data.available && <div className="shrink-0 rounded-card border border-warning/20 bg-warning/5 px-4 py-3 text-xs text-warning">资讯源未安装：{status.data.install_hint}。安装并重启后端后即可使用。</div>}
      <form className="flex shrink-0 flex-wrap gap-2" onSubmit={e => { e.preventDefault(); submitSearch() }}>
        <div className="flex min-w-0 flex-1 items-center gap-2 rounded-card border border-border bg-surface px-3"><Search className="h-4 w-4 shrink-0 text-muted" /><input value={input} onChange={e => setInput(e.target.value)} placeholder="搜索股票、行业/板块、宏观主题，如：科技行业政策、半导体设备、贵州茅台" className="h-10 min-w-0 flex-1 bg-transparent text-sm outline-none placeholder:text-muted/60" /></div>
        <button type="submit" className="h-10 rounded-btn bg-accent px-4 text-xs font-medium text-white hover:bg-accent/90">查询新闻</button>
        {search && <button type="button" onClick={() => { setSearch(null); setInput('') }} className="h-10 rounded-btn border border-border px-3 text-xs text-secondary">清除</button>}
      </form>
      <div className="flex shrink-0 flex-wrap items-center justify-between gap-2">
        <div className="flex gap-1 rounded-full border border-border/60 bg-base/60 p-1">{TABS.map(t => <button key={t.id} type="button" onClick={() => { setTab(t.id); setSearch(null); setPage(1) }} className={cn('rounded-full px-3 py-1.5 text-xs transition-colors', tab === t.id && !search ? 'bg-accent/15 text-accent' : 'text-secondary hover:text-foreground')}>{t.label}</button>)}</div>
        <div className="flex items-center gap-2 text-xs text-muted"><SlidersHorizontal className="h-3.5 w-3.5" />{[24, 72, 168].map(h => <button key={h} type="button" onClick={() => setHours(h)} className={cn('rounded px-2 py-1', hours === h ? 'bg-accent/10 text-accent' : 'hover:text-foreground')}>{h === 24 ? '24小时' : h === 72 ? '3天' : '7天'}</button>)}</div>
      </div>
      {search && <div className="shrink-0"><ResolvedInfo data={data} /></div>}
      {tab === 'channels' && !search && <div className="flex shrink-0 flex-col gap-2 pb-1 sm:flex-row sm:items-center"><select value={channel} onChange={e => { setChannel(Number(e.target.value)); setPage(1) }} className="h-9 w-full shrink-0 rounded-btn border border-border bg-surface px-2 text-xs text-secondary outline-none sm:w-auto sm:min-w-48">{currentChannels.map(c => <option key={c.id} value={c.id}>{c.id} · {c.name}</option>)}</select><span className="min-w-0 break-words text-[10px] leading-4 text-muted">行业/政策搜索会使用 AI 翻译到实际行业词表，再按综合评分排序。</span></div>}
      <NewsList data={data} loading={loading} error={error} />
      {!search && (tab === 'latest' || tab === 'channels') && <div className="flex shrink-0 justify-center"><button type="button" onClick={() => setPage(p => p + 1)} disabled={loading || !data?.has_more} className="inline-flex h-8 items-center gap-1 rounded-btn border border-border px-4 text-xs text-secondary hover:text-foreground disabled:opacity-40">加载更多<ChevronRight className="h-3 w-3" /></button></div>}
      <div className="flex shrink-0 items-center gap-2 px-1 text-[10px] leading-relaxed text-muted/70"><Newspaper className="h-3 w-3" />新闻按时间、重要性、查询相关性、行业匹配、来源权威、传播覆盖和内容质量综合评分；仅作资讯参考，不构成投资建议。</div>
    </div>
  )
}
