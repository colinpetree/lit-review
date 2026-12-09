// The dataset size a search aims for. Underneath it is how many of the most relevant papers
// each search keeps, per query and per source (the `search_limit` the server stores). A dataset
// is meant to be a narrow dive on one topic, and datasets can be pooled when evaluating, so the
// way to cover more is several narrower datasets. The values mirror search_sources.py by hand
// (SEARCH_LIMIT_CHOICES and DEFAULT_SEARCH_LIMIT); the server refuses anything else.

export const DEFAULT_SEARCH_LIMIT = 100

// The most queries the AI writes for one topic (llm.expand_query's n); each is run in every source.
export const MAX_QUERIES_PER_SEARCH = 4

const SIZES = [
  { value: 50, name: 'Narrow' },
  { value: 100, name: 'Standard' },
  { value: 200, name: 'Broad' },
  { value: 500, name: 'Very broad' },
]

export const SEARCH_LIMIT_OPTIONS = SIZES.map(({ value, name }) => ({ value, label: name }))

// A remembered value that is not a current choice falls back to the default.
export function normalizeSearchLimit(value) {
  return SEARCH_LIMIT_OPTIONS.some((option) => option.value === value) ? value : DEFAULT_SEARCH_LIMIT
}

// The size's name ("Standard"), or null for a value that is not one of the choices.
export function sizeName(limit) {
  return SIZES.find((size) => size.value === limit)?.name ?? null
}

// Roughly how many papers a new dataset will hold: from one full search's worth per source (the
// queries overlap heavily) to every query in every source keeping its limit with no overlap.
// Papers found by more than one source count once, and a niche topic can give fewer.
export function estimateDatasetSize(limit, sourceCount) {
  const sources = Math.max(0, Math.floor(sourceCount || 0))
  return { low: limit * sources, high: limit * MAX_QUERIES_PER_SEARCH * sources }
}

const count = (n) => n.toLocaleString('en-US')

// "about 100 to 400 papers", or null with no source.
export function estimateText(limit, sourceCount) {
  const { low, high } = estimateDatasetSize(limit, sourceCount)
  if (!high) return null
  return `about ${count(low)} to ${count(high)} papers`
}

// The size choices with each one's estimate for this many sources beside it in the list.
export function datasetSizeOptions(sourceCount) {
  return SEARCH_LIMIT_OPTIONS.map((option) => {
    const { low, high } = estimateDatasetSize(option.value, sourceCount)
    return high ? { ...option, hint: `${count(low)} to ${count(high)}` } : option
  })
}
