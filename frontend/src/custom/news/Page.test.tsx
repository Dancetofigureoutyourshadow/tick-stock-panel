// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { NewsPage, NewsList } from './Page'
import { StockNewsTab } from './StockNewsTab'
import { api } from '@/lib/api'

vi.mock('@/lib/api', () => ({
  api: {
    newsStatus: vi.fn(async () => ({ available: true, provider: 'eltdx', version: '3.3.5', install_hint: '' })),
    newsChannels: vi.fn(async () => ({ items: [{ id: 201, name: '财经要闻' }, { id: 207, name: '产经动态' }] })),
    newsBrief: vi.fn(async () => ({ items: [{ id: '1', rank: 1, title: '政策重点新闻', summary: '摘要', source: '证监会', published_at: '2026-11-28 10:00', importance_tier: 'policy', final_score: 92, rank_reasons: ['政策类'] }] })),
    newsPolicy: vi.fn(async () => ({ items: [] })),
    newsHome: vi.fn(async () => ({ items: [], has_more: false })),
    newsChannel: vi.fn(async () => ({ items: [], has_more: false })),
    newsQuery: vi.fn(async () => ({ items: [{ id: '2', title: '半导体设备新闻', summary: '', source: '财联社', published_at: '2026-11-28 10:00', rank: 1, importance_tier: 'industry' }], resolved: { theme: '科技', related_keywords: ['半导体', '设备'], seed_symbols: ['688981.SH'] } })),
    newsStock: vi.fn(async (_symbol: string, kind: string) => ({ items: [{ id: kind, title: kind === 'industry' ? '所属行业新闻' : '贵州茅台公告', summary: '', source: '测试', published_at: '2026-11-28 10:00', importance_tier: 'company' }], industry_name: kind === 'industry' ? '白酒' : undefined })),
  },
}))

let host: HTMLDivElement
let root: Root
let client: QueryClient

beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  host = document.createElement('div')
  document.body.append(host)
  root = createRoot(host)
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
})
afterEach(async () => {
  await act(async () => root.unmount())
  client.clear()
  host.remove()
  vi.clearAllMocks()
})
async function flush() {
  await act(async () => { await new Promise(resolve => setTimeout(resolve, 80)) })
}

it('重要新闻显示排名、层级和理由', async () => {
  await act(async () => root.render(<QueryClientProvider client={client}><NewsPage /></QueryClientProvider>))
  await flush()
  expect(host.textContent).toContain('资讯中心')
  expect(host.textContent).toContain('政策重点新闻')
  expect(host.textContent).toContain('#1')
  expect(host.textContent).toContain('政策类')
})

it('自然语言搜索展示解析出的行业和关键词', async () => {
  await act(async () => root.render(<QueryClientProvider client={client}><NewsPage /></QueryClientProvider>))
  await flush()
  const input = host.querySelector('input') as HTMLInputElement
  await act(async () => {
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set
    setter?.call(input, '科技行业政策')
    input.dispatchEvent(new Event('input', { bubbles: true }))
  })
  const form = host.querySelector('form') as HTMLFormElement
  await act(async () => form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true })))
  await flush()
  expect(api.newsQuery).toHaveBeenCalled()
  expect(host.textContent).toContain('半导体设备新闻')
  expect(host.textContent).toContain('科技')
})

it('新闻列表拒绝不安全链接并保留标题', async () => {
  await act(async () => root.render(<NewsList data={{ items: [{ id: 'x', title: '纯文本标题', summary: '', source: '测试', published_at: null, url: 'javascript:alert(1)', kind: 'home' }] }} />))
  expect(host.textContent).toContain('纯文本标题')
  expect(host.querySelector('a')).toBeNull()
})

it('新闻列表只显示一次同标题同日的重复记录', async () => {
  await act(async () => root.render(<NewsList data={{ items: [
    { id: 'copy-a', title: '重复新闻标题', summary: '', source: '测试', published_at: '2026-11-28 10:00', url: null, kind: 'channel' },
    { id: 'copy-b', title: '重复新闻标题！', summary: '', source: '测试', published_at: '2026-11-28 12:00', url: null, kind: 'channel' },
  ] }} />))
  expect(host.querySelectorAll('article')).toHaveLength(1)
})

it('股票详情支持所属行业新闻/研报', async () => {
  await act(async () => root.render(<QueryClientProvider client={client}><StockNewsTab symbol="600519.SH" name="贵州茅台" /></QueryClientProvider>))
  await flush()
  const buttons = [...host.querySelectorAll('button')]
  const industry = buttons.find(button => button.textContent?.includes('所属行业')) as HTMLButtonElement
  await act(async () => industry.click())
  await flush()
  expect(api.newsStock).toHaveBeenCalledWith('600519.SH', 'industry', 1, 30)
  expect(host.textContent).toContain('所属行业：白酒')
  expect(host.textContent).toContain('所属行业新闻')
})

it('切换个股资讯分类时不短暂显示上一分类的新闻', async () => {
  let resolveIndustry!: (value: Awaited<ReturnType<typeof api.newsStock>>) => void
  vi.mocked(api.newsStock).mockImplementation(async (_symbol, kind) => {
    if (kind === 'industry') {
      return await new Promise(resolve => { resolveIndustry = resolve })
    }
    return {
      items: [{ id: 'news-only', title: '仅属于个股新闻的标题', summary: '', source: '测试', published_at: null, url: null, kind: 'stock_news' }],
    }
  })
  await act(async () => root.render(<QueryClientProvider client={client}><StockNewsTab symbol="600519.SH" name="贵州茅台" /></QueryClientProvider>))
  await flush()
  expect(host.textContent).toContain('仅属于个股新闻的标题')

  const industry = [...host.querySelectorAll('button')].find(button => button.textContent?.includes('所属行业')) as HTMLButtonElement
  await act(async () => industry.click())
  expect(host.textContent).not.toContain('仅属于个股新闻的标题')

  await act(async () => resolveIndustry({
    items: [{ id: 'industry-only', title: '所属行业新闻', summary: '', source: '测试', published_at: null, url: null, kind: 'industry_news' }],
    industry_name: '白酒',
  }))
  await flush()
  expect(host.textContent).toContain('所属行业：白酒')
  expect(host.textContent).toContain('所属行业新闻')
})

it('切换资讯频道时清除上一频道结果并保持选择控件可见', async () => {
  let resolveChannel!: (value: Awaited<ReturnType<typeof api.newsChannel>>) => void
  vi.mocked(api.newsChannel).mockImplementation(async channel => {
    if (channel === 207) {
      return await new Promise(resolve => { resolveChannel = resolve })
    }
    return {
      items: [{ id: 'channel-201', title: '财经要闻唯一标题', summary: '', source: '测试', published_at: null, url: null, kind: 'channel' }],
      page: 1,
      page_size: 20,
      has_more: false,
    }
  })

  await act(async () => root.render(<QueryClientProvider client={client}><NewsPage /></QueryClientProvider>))
  const channelTab = [...host.querySelectorAll('button')].find(button => button.textContent === '频道') as HTMLButtonElement
  await act(async () => channelTab.click())
  await flush()
  expect(host.textContent).toContain('财经要闻唯一标题')

  const select = host.querySelector('select') as HTMLSelectElement
  expect(select.className).toContain('w-full')
  expect(select.className).toContain('shrink-0')
  await act(async () => {
    select.value = '207'
    select.dispatchEvent(new Event('change', { bubbles: true }))
  })
  expect(host.textContent).not.toContain('财经要闻唯一标题')

  await act(async () => resolveChannel({
    items: [{ id: 'channel-207', title: '产经动态唯一标题', summary: '', source: '测试', published_at: null, url: null, kind: 'channel' }],
    page: 1,
    page_size: 20,
    has_more: false,
  }))
  await flush()
  expect(host.textContent).toContain('产经动态唯一标题')
})
