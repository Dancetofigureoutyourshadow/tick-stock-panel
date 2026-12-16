// @vitest-environment jsdom
import { expect, it } from 'vitest'
import extension from './extension'

it('registers ST history as a data-page card extension', () => {
  expect(extension.id).toBe('official.st-sync')
  expect(extension.slots).toEqual([
    expect.objectContaining({ name: 'data.cards', id: 'st-history-card' }),
  ])
})
