import { describe, expect, it } from 'vitest'
import {
  DEFAULT_SEARCH_LIMIT,
  SEARCH_LIMIT_OPTIONS,
  datasetSizeOptions,
  estimateDatasetSize,
  estimateText,
  normalizeSearchLimit,
  sizeName,
} from './searchLimit'

describe('dataset size', () => {
  it('offers the choices the server accepts, with the default among them', () => {
    expect(SEARCH_LIMIT_OPTIONS.map((o) => o.value)).toEqual([50, 100, 200, 500])
    expect(SEARCH_LIMIT_OPTIONS.map((o) => o.value)).toContain(DEFAULT_SEARCH_LIMIT)
    expect(DEFAULT_SEARCH_LIMIT).toBe(100)
  })

  it('names the sizes instead of showing the per-search numbers', () => {
    expect(SEARCH_LIMIT_OPTIONS.map((o) => o.label)).toEqual(['Narrow', 'Standard', 'Broad', 'Very broad'])
    expect(sizeName(100)).toBe('Standard')
    expect(sizeName(75)).toBeNull()
  })

  it('keeps a valid remembered value', () => {
    expect(normalizeSearchLimit(200)).toBe(200)
  })

  it('falls back to the default for anything else', () => {
    for (const value of [undefined, null, 0, 75, 2500, '100', true, [100]]) {
      expect(normalizeSearchLimit(value)).toBe(DEFAULT_SEARCH_LIMIT)
    }
  })

  it('estimates from one search per source up to every query in every source', () => {
    expect(estimateDatasetSize(100, 1)).toEqual({ low: 100, high: 400 })
    expect(estimateDatasetSize(50, 3)).toEqual({ low: 150, high: 600 })
    expect(estimateText(500, 4)).toBe('about 2,000 to 8,000 papers')
  })

  it('has no estimate with no source chosen', () => {
    expect(estimateText(100, 0)).toBeNull()
    expect(datasetSizeOptions(0).every((o) => o.hint === undefined)).toBe(true)
  })

  it('puts each size range beside its choice for the sources chosen', () => {
    expect(datasetSizeOptions(2).map((o) => o.hint)).toEqual(['100 to 400', '200 to 800', '400 to 1,600', '1,000 to 4,000'])
  })
})
