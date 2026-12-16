// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { api, type NewsItem } from '@/lib/api'
import { NewsItemLink } from './NewsItemLink'

let host: HTMLDivElement
let root: Root
const item: NewsItem = {
  id: 'news-1', title: '政策新闻标题', summary: '第一段摘要\n第二段摘要',
  source: '测试来源', published_at: '2026-11-28T10:00:00', url: null, kind: 'channel',
}

beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  host = document.createElement('div')
  document.body.append(host)
  root = createRoot(host)
})
afterEach(async () => {
  await act(async () => root.unmount())
  host.remove()
})

it('keeps a valid external article as a safe native link', async () => {
  await act(async () => root.render(<NewsItemLink item={{ ...item, url: 'https://example.com/article' }} />))
  const link = host.querySelector('a')!
  expect(link.getAttribute('href')).toBe('https://example.com/article')
  expect(link.target).toBe('_blank')
  expect(link.rel).toBe('noopener noreferrer')
  expect(host.querySelector('button')).toBeNull()
})

it.each([null, '', '  ', 'javascript:alert(1)', 'data:text/html,test', 'https://'])('opens local details for missing or unsafe URL %s', async url => {
  await act(async () => root.render(<NewsItemLink item={{ ...item, url }} />))
  const trigger = host.querySelector('button')!
  expect(trigger.getAttribute('aria-haspopup')).toBe('dialog')
  await act(async () => trigger.click())
  const dialog = document.querySelector('[role="dialog"]')!
  expect(dialog.textContent).toContain(item.title)
  expect(dialog.textContent).toContain(item.summary)
  expect(dialog.textContent).toContain('测试来源')
  expect(dialog.textContent).toContain('2026-11-28 10:00')
  expect(dialog.textContent).toContain('暂无原文链接')
  expect(document.querySelector('a')).toBeNull()
})

it('shows explicit empty-summary metadata without interpreting HTML', async () => {
  await act(async () => root.render(<NewsItemLink item={{ ...item, title: '<img src=x onerror=alert(1)>', summary: '', source: '', published_at: null }} />))
  await act(async () => host.querySelector('button')!.click())
  const dialog = document.querySelector('[role="dialog"]')!
  expect(dialog.textContent).toContain('<img src=x onerror=alert(1)>')
  expect(dialog.querySelector('img')).toBeNull()
  expect(dialog.textContent).toContain('暂无摘要')
  expect(dialog.textContent).toContain('未知来源')
  expect(dialog.textContent).toContain('时间未知')
})

it('closes on Escape and restores focus without closing the stock parent', async () => {
  await act(async () => root.render(<NewsItemLink item={item} />))
  const trigger = host.querySelector('button')!
  trigger.focus()
  await act(async () => trigger.click())
  await act(async () => { await new Promise<void>(resolve => requestAnimationFrame(() => resolve())) })
  const parentClose = vi.fn()
  document.addEventListener('keydown', parentClose)
  try {
    await act(async () => document.activeElement!.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true })))
    expect(document.querySelector('[role="dialog"]')).toBeNull()
    expect(document.activeElement).toBe(trigger)
    expect(parentClose).not.toHaveBeenCalled()
  } finally {
    document.removeEventListener('keydown', parentClose)
  }
})

it('loads a mapped detail body only after the title opens', async () => {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const detailSpy = vi.spyOn(api, 'newsDetail').mockResolvedValue({
    available: true, detail_type: 'hyyb', record_id: '123', title: '行业研报',
    body: '加载到的研报正文', published_at: null, source: '', url: null,
  })
  try {
    await act(async () => root.render(
      <QueryClientProvider client={queryClient}>
        <NewsItemLink item={{ ...item, detail_type: 'hyyb', detail_id: '123' }} />
      </QueryClientProvider>,
    ))
    expect(detailSpy).not.toHaveBeenCalled()
    await act(async () => host.querySelector('button')!.click())
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 20)) })
    expect(detailSpy).toHaveBeenCalledWith('hyyb', '123', undefined)
    expect(document.querySelector('[role="dialog"]')?.textContent).toContain('加载到的研报正文')
  } finally {
    detailSpy.mockRestore()
    queryClient.clear()
  }
})

it('keeps stock-navigation arrow keys inside the detail dialog', async () => {
  await act(async () => root.render(<NewsItemLink item={item} />))
  await act(async () => host.querySelector('button')!.click())
  const navigateStock = vi.fn()
  document.addEventListener('keydown', navigateStock)
  try {
    const close = document.querySelector<HTMLButtonElement>('[aria-label="关闭资讯详情"]')!
    close.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }))
    close.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowLeft', bubbles: true }))
    expect(navigateStock).not.toHaveBeenCalled()
    await act(async () => close.click())
    expect(document.querySelector('[role="dialog"]')).toBeNull()
  } finally {
    document.removeEventListener('keydown', navigateStock)
  }
})
