import { describe, expect, it } from 'vitest'
import { isKnownOrdinarySecurity } from './security-status'

describe('plugin historical security status', () => {
  it('uses explicit history flags regardless of display name', () => {
    const ordinary = { name: '*ST旧快照', is_st: false, is_delisted: false }
    const risk = { name: '普通快照', is_st: true, is_delisted: false }
    expect(isKnownOrdinarySecurity(ordinary)).toBe(true)
    expect(isKnownOrdinarySecurity(risk)).toBe(false)
  })
  it('excludes missing and unknown history', () => {
    expect(isKnownOrdinarySecurity({})).toBe(false)
    expect(isKnownOrdinarySecurity({ is_st: null, is_delisted: false })).toBe(false)
    expect(isKnownOrdinarySecurity({ is_st: false, is_delisted: null })).toBe(false)
    expect(isKnownOrdinarySecurity({ is_st: false, is_delisted: true })).toBe(false)
  })
  it('does not apply stock history requirements to funds or indices', () => {
    expect(isKnownOrdinarySecurity({ asset_type: 'etf' })).toBe(true)
    expect(isKnownOrdinarySecurity({ asset_type: 'index' })).toBe(true)
  })
})
