// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { PaperFillsByDateModal } from './Page'

const TEST_DATE = '2026-12-10'
const SYMBOL = '600519.SH'

vi.mock('@/lib/kline', () => ({ cnToday: () => TEST_DATE }))
vi.mock('@/lib/api', () => ({
  api: {
    paperFillsByDate: vi.fn(async (date: string) => ({
      date,
      groups: date === TEST_DATE
        ? [
            { account: 'acc_a', name: '策略A', status: 'active', fills: [] },
            {
              account: 'acc_b',
              name: '策略B',
              status: 'active',
              fills: [
                {
                  seq: 1,
                  ts: '2026-12-10T10:18:00+08:00',
                  date,
                  order_id: 'o1',
                  symbol: SYMBOL,
                  asset_type: 'stock',
                  side: 'buy' as const,
                  qty: 100,
                  price: 1490,
                  fee: 5,
                  kind: 'fill' as const,
                },
                {
                  seq: 2,
                  ts: '2026-12-10T15:00:00+08:00',
                  date,
                  order_id: 'o2',
                  symbol: SYMBOL,
                  asset_type: 'stock',
                  side: 'sell' as const,
                  qty: 100,
                  price: 1500,
                  fee: 5,
                  kind: 'fill' as const,
                },
              ],
            },
          ]
        : [],
    })),
    instrumentNames: vi.fn(async () => ({ names: { [SYMBOL]: '贵州茅台' } })),
  },
}))

vi.mock('@/components/StockPreviewDialog', () => ({
  StockPreviewDialog: ({ symbol, name, chartMarkers, extraPriceLines, onClose }: any) =>
    symbol
      ? <div data-testid="preview" data-markers={JSON.stringify(chartMarkers ?? [])} data-lines={JSON.stringify(extraPriceLines ?? [])}>
          {symbol} {name}<button onClick={onClose}>关闭预览</button>
        </div>
      : null,
}))

import { api } from '@/lib/api'
const fillsByDate = api.paperFillsByDate as unknown as ReturnType<typeof vi.fn>

let host: HTMLDivElement
let root: Root
let qc: QueryClient

beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  host = document.createElement('div')
  document.body.append(host)
  root = createRoot(host)
  qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  fillsByDate.mockClear()
})

afterEach(async () => {
  await act(async () => root.unmount())
  qc.clear()
  host.remove()
  vi.restoreAllMocks()
})

it('按账户分类展示指定日期成交记录，并可点击账户', async () => {
  const onSelectAccount = vi.fn()
  await act(async () => {
    root.render(
      <QueryClientProvider client={qc}>
        <PaperFillsByDateModal onClose={() => {}} onSelectAccount={onSelectAccount} />
      </QueryClientProvider>,
    )
  })
  await act(async () => { await new Promise(resolve => setTimeout(resolve, 50)) })
  await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)) })

  expect(host.textContent).toContain('成交记录')
  expect(host.textContent).toContain('共 2 笔')
  expect(host.textContent).toContain('策略B')
  expect(host.textContent).toContain(SYMBOL)
  expect(host.textContent).toContain('贵州茅台')
  expect(document.querySelectorAll('section').length).toBe(1)
  expect(fillsByDate).toHaveBeenCalledWith(TEST_DATE)

  const accountButton = [...document.querySelectorAll('button')].find(b => b.textContent === '策略B') as HTMLButtonElement
  await act(async () => accountButton.click())
  expect(onSelectAccount).toHaveBeenCalledWith('acc_b')

  const fillButton = [...document.querySelectorAll('button')].find(b => b.title?.includes(SYMBOL)) as HTMLButtonElement
  await act(async () => fillButton.click())
  await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)) })
  const preview = document.querySelector('[data-testid="preview"]') as HTMLElement
  expect(preview?.textContent).toContain('贵州茅台')
  expect(JSON.parse(preview.dataset.markers ?? '[]')).toEqual([
    { date: TEST_DATE, kind: 'buy', label: '买 1,490.000 10:18' },
    { date: TEST_DATE, kind: 'sell', label: '卖 1,500.000 15:00' },
  ])
  expect(JSON.parse(preview.dataset.lines ?? '[]')).toEqual([
    {
      value: 1490,
      label: '买入 1,490.000',
      color: '#12B76A',
      start: TEST_DATE,
      end: TEST_DATE,
    },
    {
      value: 1500,
      label: '卖出 1,500.000',
      color: '#F04438',
      start: TEST_DATE,
      end: TEST_DATE,
    },
  ])
})
