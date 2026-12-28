// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { expect, it, vi } from 'vitest'
import type { LimitLadderStock } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { storage } from '@/lib/storage'
import { LimitUpLadder } from './Page'

vi.mock('@/components/StockPreviewDialog', () => ({
  StockPreviewDialog: ({ symbol, name }: { symbol: string | null; name: string }) =>
    symbol && <div data-preview={symbol}>{name}</div>,
}))

if (!globalThis.localStorage) {
  Object.defineProperty(globalThis, 'localStorage', {
    value: {
      clear: vi.fn(),
      getItem: vi.fn(() => null),
      setItem: vi.fn(),
      removeItem: vi.fn(),
    },
  })
}

it.each(['up', 'down'] as const)('keeps names, stock navigation and the requested ladder in %s mode', async direction => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  localStorage.clear()
  const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity, retry: false } } })
  client.setQueryData(QK.capabilities, {})
  client.setQueryData(QK.preferences, {})
  client.setQueryData(QK.monitorRules, { rules: [] })
  const requestedDate = direction === 'down' ? '2026-11-10' : undefined
  const path = requestedDate ? `/limit-ladder?direction=down&date=${requestedDate}` : '/limit-ladder'
  const status = direction === 'down' ? 'limit_down' : 'limit_up'
  client.setQueryData([...QK.limitLadder(requestedDate), undefined, direction], {
    as_of: '2026-11-10',
    tiers: [{ boards: 3, count: 4, stocks: [
      { symbol: '002623.SZ', name: null, is_st: false, is_delisted: false, status, consecutive_limit_ups: 3, is_one_word: true },
      { symbol: '002708.SZ', name: '', is_st: false, is_delisted: false, status, consecutive_limit_ups: 3 },
      { symbol: '600000.SH', name: '   ', is_st: false, is_delisted: false, status, consecutive_limit_ups: 3 },
      { symbol: '603706.SH', name: '东方环宇', is_st: false, is_delisted: false, status, consecutive_limit_ups: 3 },
    ] }],
  })
  const otherDirection = direction === 'up' ? 'down' : 'up'
  client.setQueryData([...QK.limitLadder(requestedDate), undefined, otherDirection], { as_of: '2026-11-10', tiers: [] })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const scrollTo = vi.spyOn(window, 'scrollTo').mockImplementation(() => {})
  try {
    await act(async () => root.render(<QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]} future={{ v7_startTransition: true, v7_relativeSplatPath: true }}><LimitUpLadder /></MemoryRouter>
    </QueryClientProvider>))
    expect(host.querySelectorAll('[title="名称数据缺失，请同步标的信息"]')).toHaveLength(3)
    expect(host.textContent).toContain(direction === 'down' ? '连跌梯队' : '连板梯队')
    expect(storage.limitLadderDirection.get('up')).toBe('up')
    expect(host.textContent).toContain('东方环宇')
    for (const code of ['002623', '002708', '600000', '603706']) expect(host.textContent).toContain(code)
    const card = [...host.querySelectorAll<HTMLElement>('[role=button]')].find(el => el.textContent?.includes('002623'))!
    await act(async () => card.click())
    expect(host.querySelector('[data-preview]')?.getAttribute('data-preview')).toBe('002623.SZ')
    expect(host.querySelector('[data-preview]')?.textContent).toBe('')
  } finally {
    await act(async () => root.unmount())
    client.clear()
    scrollTo.mockRestore()
    host.remove()
  }
})

it('counts limit-ups and limit-downs by board filters, hides ST across boards by default, and ignores status tabs', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  localStorage.clear()
  const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity, retry: false } } })
  client.setQueryData(QK.capabilities, {})
  client.setQueryData(QK.preferences, {})
  client.setQueryData(QK.monitorRules, { rules: [] })

  const stock = (symbol: string, is_st = false, status: LimitLadderStock['status'] = 'limit_up'): LimitLadderStock => ({
    symbol, is_st, is_delisted: false, status,
  })
  const upStocks = [
    ...Array.from({ length: 12 }, (_, i) => stock(`${600000 + i}.SH`)),
    ...Array.from({ length: 4 }, (_, i) => stock(`${300001 + i}.SZ`)),
    ...Array.from({ length: 4 }, (_, i) => stock(`${688001 + i}.SH`)),
    ...Array.from({ length: 4 }, (_, i) => stock(`${830001 + i}.BJ`)),
    stock('600098.SH', true), stock('600099.SH', true),
    stock('300338.SZ', true), stock('300339.SZ', true), stock('688099.SH', true),
    stock('600050.SH', false, 'broken'),
  ]
  const highTierBroken = stock('600060.SH', false, 'broken')
  const downStocks = [
    ...Array.from({ length: 4 }, (_, i) => stock(`${601000 + i}.SH`, false, 'limit_down')),
    ...Array.from({ length: 2 }, (_, i) => stock(`${301001 + i}.SZ`, false, 'limit_down')),
    stock('688010.SH', false, 'limit_down'), stock('830010.BJ', false, 'limit_down'),
    stock('301010.SZ', true, 'limit_down'), stock('688011.SH', true, 'limit_down'),
  ]
  client.setQueryData([...QK.limitLadder(undefined), undefined, 'up'], {
    as_of: '2026-12-25', tiers: [
      { boards: 4, count: 1, stocks: [highTierBroken] },
      { boards: 1, count: upStocks.length, stocks: upStocks },
    ], counts: { up: 29, down: 10 },
  })
  client.setQueryData([...QK.limitLadder(undefined), undefined, 'down'], {
    as_of: '2026-12-25', tiers: [{ boards: 1, count: downStocks.length, stocks: downStocks }], counts: { up: 29, down: 10 },
  })

  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const scrollTo = vi.spyOn(window, 'scrollTo').mockImplementation(() => {})
  const click = (label: string) => {
    const button = [...host.querySelectorAll<HTMLButtonElement>('button')].find(el => el.textContent?.trim() === label)
    if (!button) throw new Error(`button not found: ${label}`)
    button.click()
  }
  const badgeCount = (label: string) => {
    const button = [...host.querySelectorAll<HTMLButtonElement>('button')].find(el => el.children[0]?.textContent === label && el.children.length === 2)
    return button?.children[1]?.textContent
  }
  try {
    await act(async () => root.render(<QueryClientProvider client={client}>
      <MemoryRouter initialEntries={['/limit-ladder']} future={{ v7_startTransition: true, v7_relativeSplatPath: true }}><LimitUpLadder /></MemoryRouter>
    </QueryClientProvider>))
    expect(badgeCount('涨停')).toBe('24')
    expect(badgeCount('跌停')).toBe('8')
    expect(host.textContent).toContain('首板·24')
    expect(host.textContent).not.toContain('4板·0')
    expect(host.textContent).not.toContain('300338')
    expect(host.textContent).not.toContain('688099')

    await act(async () => click('ST'))
    expect(badgeCount('涨停')).toBe('29')
    expect(badgeCount('跌停')).toBe('10')
    expect(host.textContent).toContain('首板·29')
    expect(host.textContent).toContain('300338')
    expect(host.textContent).toContain('688099')

    await act(async () => {
      click('创业板')
      click('科创板')
      click('北交所')
      click('ST')
    })
    expect(badgeCount('涨停')).toBe('12')
    expect(badgeCount('跌停')).toBe('4')

    await act(async () => {
      click('涨停')
      click('炸板')
    })
    expect(badgeCount('涨停')).toBe('12')
    expect(host.textContent).toContain('首板·12')
  } finally {
    await act(async () => root.unmount())
    client.clear()
    scrollTo.mockRestore()
    host.remove()
  }
})
