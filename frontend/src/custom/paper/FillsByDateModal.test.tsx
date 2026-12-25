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
                  ts: '2026-12-10T15:00:00+08:00',
                  date,
                  order_id: 'sell-b',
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
    paperPendingOrdersByAccount: vi.fn(async () => ({ groups: [] })),
    paperRounds: vi.fn(async (account: string) => ({ rounds: account === 'acc_b' ? [{
      symbol: SYMBOL,
      open_date: '2026-12-08',
      close_date: TEST_DATE,
      qty: 100,
      buy_price: 1480,
      sell_price: 1500,
      open_order_id: 'buy-b',
      close_order_id: 'sell-b',
      holding_days: 2,
      pnl: 1990,
      pnl_pct: 1.34,
    }] : [] })),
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
const pendingOrdersByAccount = api.paperPendingOrdersByAccount as unknown as ReturnType<typeof vi.fn>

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
  pendingOrdersByAccount.mockClear()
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
  expect(host.textContent).toContain('共 1 笔')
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
    { date: '2026-12-08', kind: 'buy', label: '买 100股 @1,480.000', trade: { chartPrice: 1480 } },
    { date: TEST_DATE, kind: 'sell', label: '卖 100股 @1,500.000', trade: { chartPrice: 1500 } },
  ])
  expect(JSON.parse(preview.dataset.lines ?? '[]')).toEqual([
    {
      value: 1480,
      label: '回合买入 1,480.000 ×100',
      color: '#12B76E',
      start: '2026-12-08',
      end: TEST_DATE,
    },
    {
      value: 1500,
      label: '回合卖出 1,500.000 ×100',
      color: '#F04438',
      start: '2026-12-08',
      end: TEST_DATE,
    },
  ])
})

it('所选账户的成交预览不混入其他账户同日同标的买卖', async () => {
  const fill = {
    seq: 1,
    ts: `${TEST_DATE}T10:18:00+08:00`,
    date: TEST_DATE,
    order_id: 'buy-a',
    symbol: SYMBOL,
    asset_type: 'stock',
    side: 'buy',
    qty: 100,
    price: 1490,
    fee: 5,
    kind: 'fill',
  }
  fillsByDate.mockResolvedValueOnce({
    date: TEST_DATE,
    groups: [
      { account: 'acc_a', name: '策略A', status: 'active', fills: [fill] },
      {
        account: 'acc_b', name: '策略B', status: 'active',
        fills: [{ ...fill, order_id: 'sell-b', side: 'sell', price: 1500, ts: `${TEST_DATE}T15:00:00+08:00` }],
      },
    ],
  })
  await act(async () => {
    root.render(
      <QueryClientProvider client={qc}>
        <PaperFillsByDateModal onClose={() => {}} onSelectAccount={() => {}} />
      </QueryClientProvider>,
    )
  })
  await act(async () => { await new Promise(resolve => setTimeout(resolve, 50)) })
  const sections = [...document.querySelectorAll('section')]
  const sellButton = sections[1].querySelector(`button[title*="${SYMBOL}"]`) as HTMLButtonElement
  await act(async () => sellButton.click())
  await act(async () => { await new Promise(resolve => setTimeout(resolve, 50)) })
  let preview = document.querySelector('[data-testid="preview"]') as HTMLElement
  expect(JSON.parse(preview.dataset.markers ?? '[]')).toEqual([
    { date: '2026-12-08', kind: 'buy', label: '买 100股 @1,480.000', trade: { chartPrice: 1480 } },
    { date: TEST_DATE, kind: 'sell', label: '卖 100股 @1,500.000', trade: { chartPrice: 1500 } },
  ])
  expect(JSON.parse(preview.dataset.lines ?? '[]')).toEqual([
    { value: 1480, label: '回合买入 1,480.000 ×100', color: '#12B76E', start: '2026-12-08', end: TEST_DATE },
    { value: 1500, label: '回合卖出 1,500.000 ×100', color: '#F04438', start: '2026-12-08', end: TEST_DATE },
  ])

  const buyButton = sections[0].querySelector(`button[title*="${SYMBOL}"]`) as HTMLButtonElement
  await act(async () => buyButton.click())
  preview = document.querySelector('[data-testid="preview"]') as HTMLElement
  expect(JSON.parse(preview.dataset.markers ?? '[]')).toEqual([
    { date: TEST_DATE, kind: 'buy', label: '买 100股 @1,490.000 未平仓', trade: { chartPrice: 1490 } },
  ])
  expect(JSON.parse(preview.dataset.lines ?? '[]')).toEqual([
    { value: 1490, label: '买入 1,490.000 · 尚未平仓', color: '#12B76E', start: TEST_DATE, end: TEST_DATE },
  ])
})

it('在同一弹窗按账户展示待成交订单并可跳转账户', async () => {
  pendingOrdersByAccount.mockResolvedValueOnce({
    groups: [{
      account: 'acc_pending',
      name: '待成交账户',
      status: 'active',
      orders: [{
        id: 'pending-1',
        symbol: SYMBOL,
        asset_type: 'stock',
        side: 'buy',
        qty: 100,
        order_type: 'next_open',
        status: 'pending',
        ref_price: 1500,
        postponed: 1,
        source: 'auto:rule-a',
        created_at: '2026-12-10T10:18:00+08:00',
      }],
    }],
  })
  const onSelectAccount = vi.fn()
  await act(async () => {
    root.render(
      <QueryClientProvider client={qc}>
        <PaperFillsByDateModal onClose={() => {}} onSelectAccount={onSelectAccount} />
      </QueryClientProvider>,
    )
  })
  await act(async () => { await new Promise(resolve => setTimeout(resolve, 50)) })

  const pendingTab = [...document.querySelectorAll('button')].find(button => button.textContent === '待成交记录') as HTMLButtonElement
  await act(async () => pendingTab.click())
  await act(async () => { await new Promise(resolve => setTimeout(resolve, 50)) })

  expect(pendingOrdersByAccount).toHaveBeenCalledTimes(1)
  expect(host.textContent).toContain('共 1 笔')
  expect(host.textContent).toContain('待成交账户')
  expect(host.textContent).toContain(SYMBOL)
  expect(host.textContent).toContain('贵州茅台')
  expect(host.textContent).toContain('次日开盘')
  expect(host.textContent).toContain('排队 1/3')
  expect(host.textContent).toContain('自动跟单')
  expect(document.querySelectorAll('section').length).toBe(1)

  const accountButton = [...document.querySelectorAll('button')].find(button => button.textContent === '待成交账户') as HTMLButtonElement
  await act(async () => accountButton.click())
  expect(onSelectAccount).toHaveBeenCalledWith('acc_pending')
})

it('待成交记录加载失败后可重试并显示空状态', async () => {
  pendingOrdersByAccount
    .mockRejectedValueOnce(new Error('offline'))
    .mockResolvedValueOnce({ groups: [{ account: 'acc_empty', name: '空账户', status: 'active', orders: [] }] })
  await act(async () => {
    root.render(
      <QueryClientProvider client={qc}>
        <PaperFillsByDateModal onClose={() => {}} onSelectAccount={() => {}} />
      </QueryClientProvider>,
    )
  })
  await act(async () => { await new Promise(resolve => setTimeout(resolve, 50)) })
  const pendingTab = [...document.querySelectorAll('button')].find(button => button.textContent === '待成交记录') as HTMLButtonElement
  await act(async () => pendingTab.click())
  await act(async () => { await new Promise(resolve => setTimeout(resolve, 50)) })
  expect(host.textContent).toContain('待成交记录加载失败')

  const retry = [...document.querySelectorAll('button')].find(button => button.textContent === '重试') as HTMLButtonElement
  await act(async () => retry.click())
  await act(async () => { await new Promise(resolve => setTimeout(resolve, 50)) })
  expect(host.textContent).toContain('当前没有待成交订单')
  expect(pendingOrdersByAccount).toHaveBeenCalledTimes(2)
})
