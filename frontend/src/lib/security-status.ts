export interface SecurityStatus {
  asset_type?: string | null
  is_st?: boolean | null
  is_delisted?: boolean | null
}

/** Status comes from dated plugin events; display/realtime names are labels. */
export function isKnownOrdinarySecurity(row: SecurityStatus): boolean {
  if (row.asset_type === 'etf' || row.asset_type === 'index') return true
  return row.is_st === false && row.is_delisted === false
}
