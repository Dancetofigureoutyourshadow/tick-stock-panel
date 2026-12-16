// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { api } from '@/lib/api'
import { finalizeFrontendExtensions } from '@/extensions/registry'
import { AuctionView } from './Page'

vi.mock('@/lib/api', () => ({ api: {
  preferences: vi.fn(async () => ({ auction_push_schedule: { enabled: false, hour: 9, minute: 25 } })),
  updateAuctionPush: vi.fn(async (enabled: boolean, hour: number, minute: number) => ({ auction_push_schedule: { enabled, hour, minute } })),
  auctionBenchmark: vi.fn(async (date?: string) => ({
    state: 'ok',
    requested_date: date ?? null,
    trade_date: date ?? '2026-01-05',
    count: 1,
    items: [{ thscode: '600519.SH', ticker: '600519', name: '贵州茅台', auction_pct: 3, tags: [], day0_oc: 0.01, day0_pct: 0.02, d1_pct: 0.03 }],
  })),
} }))
vi.mock('@/components/DatePicker', () => ({
  DatePicker: ({ value, onChange }: { value: string; onChange: (v: string) => void }) => (
    <button data-testid="date" data-value={value} onClick={() => onChange('2026-01-04')}>选日期</button>
  ),
}))

let host: HTMLDivElement
let root: Root
let qc: QueryClient

beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  finalizeFrontendExtensions(new Set())
  host = document.createElement('div'); document.body.append(host)
  root = createRoot(host)
  qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
})
afterEach(async () => { await act(async () => root.unmount()); qc.clear(); host.remove(); vi.clearAllMocks() })

async function flush() { await act(async () => { await new Promise(r => setTimeout(r, 100)) }) }
async function click(testId: string) {
  const el = document.querySelector(`[data-testid="${testId}"]`) as HTMLButtonElement
  await act(async () => el.click())
  await flush()
}

it('竞价异动可按历史日期查询，并可返回最新一期', async () => {
  await act(async () => root.render(
    <QueryClientProvider client={qc}><AuctionView onOpenStock={() => {}} /></QueryClientProvider>,
  ))
  await flush()

  expect(api.auctionBenchmark).toHaveBeenCalledWith(undefined)
  expect(host.textContent).toContain('2026-01-05')

  await click('date')
  expect(api.auctionBenchmark).toHaveBeenCalledWith('2026-01-04')
  expect(host.textContent).toContain('2026-01-04')

  await click('reset-date')
  expect(host.textContent).toContain('2026-01-05')
  expect((document.querySelector('[data-testid="date"]') as HTMLElement).getAttribute('data-value')).toBe('')
})

it('左右箭头按天前后切换', async () => {
  await act(async () => root.render(
    <QueryClientProvider client={qc}><AuctionView onOpenStock={() => {}} /></QueryClientProvider>,
  ))
  await flush()

  await click('next-day')
  expect(api.auctionBenchmark).toHaveBeenCalledWith('2026-01-06')
  expect((document.querySelector('[data-testid="date"]') as HTMLElement).getAttribute('data-value')).toBe('2026-01-06')

  await click('prev-day')
  expect(api.auctionBenchmark).toHaveBeenCalledWith('2026-01-05')
  expect((document.querySelector('[data-testid="date"]') as HTMLElement).getAttribute('data-value')).toBe('2026-01-05')
})
