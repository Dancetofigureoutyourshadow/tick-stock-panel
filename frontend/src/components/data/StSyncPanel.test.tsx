// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { expect, it, vi } from 'vitest'
import { api } from '@/lib/api'
import { StSyncPanel } from './StSyncPanel'

it('submits the selected history range and exposes the shared pipeline job', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  const submit = vi.spyOn(api, 'pipelineStRun').mockResolvedValue({ job_id: 'st-job' })
  const started = vi.fn()
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const client = new QueryClient()
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><StSyncPanel disabled={false} onStarted={started} /></QueryClientProvider>))
    const input = host.querySelector<HTMLInputElement>('[aria-label="ST 开始日期"]')!
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, '2026-01-01')
      input.dispatchEvent(new Event('input', { bubbles: true }))
      input.dispatchEvent(new Event('change', { bubbles: true }))
    })
    await act(async () => { host.querySelector('button')!.click(); await new Promise(resolve => setTimeout(resolve, 5)) })
    expect(submit).toHaveBeenCalledWith({ start_date: '2026-01-01', end_date: undefined })
    expect(started).toHaveBeenCalledWith('st-job')
  } finally {
    await act(async () => root.unmount())
    client.clear()
    submit.mockRestore()
    host.remove()
  }
})
