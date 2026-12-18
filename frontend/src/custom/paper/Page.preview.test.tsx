// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { AccountPanel } from './Page'

const SYMBOL = '600519.SH'
const holding = { symbol: SYMBOL, qty: 100, available_qty: 100, avg_cost: 100, last_price: 110, market_value: 11000, pnl: 1000, pnl_pct: 10 }
const order = { id: 'o1', symbol: SYMBOL, side: 'buy', qty: 100, order_type: 'market', status: 'filled', fill_price: 100, postponed: 0, reason: null }
const fill = { seq: 1, date: '2024-01-01', symbol: SYMBOL, side: 'buy', qty: 100, price: 100, fee: 5, kind: 'fill', order_id: 'o1' }
const otherFill = { seq: 2, date: '2024-02-02', symbol: '000001.SZ', side: 'sell', qty: 10, price: 12, fee: 2, kind: 'fill', order_id: 'o2' }
const round = {
  symbol: SYMBOL, qty: 100, open_date: '2024-01-01', close_date: '2024-01-10',
  buy_price: 100, sell_price: 110, open_order_id: 'o1', close_order_id: 'o3',
  holding_days: 9, pnl: 1000, pnl_pct: 10,
}

vi.mock('@/lib/api', () => ({ api: {
  paperOverview: vi.fn(async () => ({ initialized: true, status: 'active', holdings: [holding], cash: 100000, total: 111000, market_value: 11000, total_pnl: 1000, initial_cash: 100000 })),
  paperOrders: vi.fn(async () => ({ orders: [order] })),
  paperTrades: vi.fn(async () => ({ fills: [fill, otherFill] })),
  paperNav: vi.fn(async () => ({ nav: [] })),
  paperStats: vi.fn(async () => ({})),
  paperRounds: vi.fn(async () => ({ rounds: [round] })),
  instrumentNames: vi.fn(async () => ({ names: { '600519.SH': '贵州茅台' } })),
  instrumentSearch: vi.fn(async () => ({ results: [] })),
  paperAutoRules: vi.fn(async () => ({ rules: [] })),
  screenerStrategies: vi.fn(async () => ({ presets: [] })),
  monitorRulesList: vi.fn(async () => ({ rules: [] })),
} }))
vi.mock('@/components/StockPreviewDialog', () => ({
  StockPreviewDialog: ({ symbol, name, onClose, chartMarkers, extraPriceLines }: any) =>
    symbol ? <div data-testid="preview" data-markers={JSON.stringify(chartMarkers ?? [])} data-lines={JSON.stringify(extraPriceLines ?? [])}>
      {symbol} {name}<button onClick={onClose}>关闭预览</button>
    </div> : null,
}))
vi.mock('./StrategyExecutionPanel', () => ({ StrategyExecutionPanel: () => null }))

let host: HTMLDivElement
let root: Root
let qc: QueryClient

beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  host = document.createElement('div'); document.body.append(host)
  root = createRoot(host)
  qc = new QueryClient({ defaultOptions: { queries: { retry: false, queryFn: async () => ({}) } } })
})
afterEach(async () => { await act(async () => root.unmount()); qc.clear(); host.remove() })

async function flush() { await act(async () => { await new Promise(r => setTimeout(r, 80)) }) }
async function render() {
  await act(async () => root.render(<QueryClientProvider client={qc}><AccountPanel acc="acc1" name="测试账户" /></QueryClientProvider>))
  await flush()
}
function symbolButtons() { return [...document.querySelectorAll('button[title^="查看 "]')] as HTMLButtonElement[] }
function preview() { return document.querySelector('[data-testid="preview"]') }
async function openAt(index: number) {
  await act(async () => symbolButtons()[index].click())
  await flush()
}
async function closePreview() {
  await act(async () => (preview()!.querySelector('button') as HTMLButtonElement).click())
  await flush()
  expect(preview()).toBeNull()
}
async function clickTab(label: string) {
  const btn = [...document.querySelectorAll('button')].find(b => b.textContent?.includes(label))!
  await act(async () => btn.click())
  await flush()
}

it('点击持仓/订单/成交台账/回合明细的代码或名称均打开股票详情弹窗', async () => {
  await render()
  expect(host.textContent).toContain('当前持仓')
  expect(host.textContent).toContain(SYMBOL)

  // 默认 tab=orders: 持仓按钮 + 订单按钮
  expect(symbolButtons().length).toBe(2)
  await openAt(0)
  expect(preview()!.textContent).toContain(SYMBOL)
  expect(preview()!.textContent).toContain('贵州茅台')
  expect(JSON.parse(preview()!.getAttribute('data-markers') ?? '[]')).toEqual([
    { date: '2024-01-01', kind: 'buy', label: '买 100股 @100.000', trade: { chartPrice: 100 } },
    { date: '2024-01-10', kind: 'sell', label: '卖 100股 @110.000', trade: { chartPrice: 110 } },
  ])
  expect(JSON.parse(preview()!.getAttribute('data-lines') ?? '[]')).toEqual([
    { value: 100, color: '#F59E0B' },
  ])
  await closePreview()
  await openAt(1)
  expect(preview()!.textContent).toContain(SYMBOL)
  await closePreview()

  // 成交台账 tab: 持仓按钮 + 台账按钮
  await clickTab('成交台账')
  await openAt(1)
  expect(preview()!.textContent).toContain(SYMBOL)
  await closePreview()

  // 回合明细 tab: 持仓按钮 + 回合按钮
  await clickTab('回合明细')
  await openAt(1)
  expect(preview()!.textContent).toContain(SYMBOL)
  await closePreview()
})
