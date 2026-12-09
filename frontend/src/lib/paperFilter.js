import { sortSourceIds } from './paperSources'

export const EMPTY_PAPER_FILTER = {
  query: '',
  missingAbstractOnly: false,
  newOnly: false, // only papers the latest check for new papers added (dataset page)
  hideRetracted: false,
  yearFrom: '',
  yearTo: '',
  minCitations: '',
  readState: 'all', // 'all' | 'read' | 'unread'
  relevance: 'all', // 'all' | 'relevant' | 'neutral' | 'not_relevant' (run results only)
  source: 'all', // 'all' or a paper source id: only papers that source found (their `found_in`)
}

// The paper sources that found at least one of these papers, in the order sources are listed.
export function paperSourcesIn(papers) {
  return sortSourceIds((papers || []).flatMap((paper) => paper.found_in || []))
}

export const DEFAULT_PAPER_SORT = 'date-desc'

export const PAPER_SORT_OPTIONS = [
  { value: 'date-desc', label: 'Newest first' },
  { value: 'date-asc', label: 'Oldest first' },
  { value: 'citations-desc', label: 'Most cited' },
  { value: 'citations-asc', label: 'Least cited' },
]

// Run results add the grade sorts in front of the dataset ones.
export const DEFAULT_RUN_SORT = 'score-desc'

export const RUN_SORT_OPTIONS = [
  { value: 'score-desc', label: 'Highest grade' },
  { value: 'score-asc', label: 'Lowest grade' },
  ...PAPER_SORT_OPTIONS,
]

function toNumber(value) {
  if (value === '' || value === null || value === undefined) return null
  const n = Number(value)
  return Number.isFinite(n) ? n : null
}

export function isPaperFilterActive(filter) {
  return (
    Boolean(filter.query.trim()) ||
    filter.missingAbstractOnly ||
    filter.newOnly ||
    filter.hideRetracted ||
    toNumber(filter.yearFrom) !== null ||
    toNumber(filter.yearTo) !== null ||
    toNumber(filter.minCitations) !== null ||
    filter.readState !== 'all' ||
    filter.relevance !== 'all' ||
    (filter.source ?? 'all') !== 'all'
  )
}

// Every whitespace-separated term in the query must appear (case-insensitive)
// somewhere in the paper's title, authors, venue, year or abstract.
export function filterPapers(papers, filter) {
  if (!isPaperFilterActive(filter)) return papers
  const terms = filter.query.toLowerCase().split(/\s+/).filter(Boolean)
  const yearFrom = toNumber(filter.yearFrom)
  const yearTo = toNumber(filter.yearTo)
  const minCitations = toNumber(filter.minCitations)
  return papers.filter((paper) => {
    if (filter.missingAbstractOnly && (paper.abstract || '').trim()) return false
    if (filter.newOnly && !paper.is_new) return false
    if (filter.hideRetracted && paper.is_retracted) return false
    if (filter.readState === 'read' && !paper.read) return false
    if (filter.readState === 'unread' && paper.read) return false
    // Papers without a result yet have no relevance, which counts as neutral.
    if (filter.relevance !== 'all' && (paper.relevance || 'neutral') !== filter.relevance) return false
    // A paper whose sources are not known is out of any one source.
    if ((filter.source ?? 'all') !== 'all' && !(paper.found_in || []).includes(filter.source)) return false
    // A paper with no year is out of any year range (null would otherwise
    // compare as 0 and pass an upper bound).
    if ((yearFrom !== null || yearTo !== null) && (paper.year === null || paper.year === undefined)) return false
    if (yearFrom !== null && !(paper.year >= yearFrom)) return false
    if (yearTo !== null && !(paper.year <= yearTo)) return false
    if (minCitations !== null && !((paper.citation_count ?? 0) >= minCitations)) return false
    if (!terms.length) return true
    const haystack = [paper.title, (paper.authors || []).join(' '), paper.venue, paper.year, paper.abstract]
      .filter(Boolean)
      .join(' ')
      .toLowerCase()
    return terms.every((term) => haystack.includes(term))
  })
}

// Publication dates are ISO strings, so they compare correctly as text; the
// year stands in when a source gave no full date. Papers missing the sort
// value always go last, in either direction. On a run that is still being
// graded, every graded paper comes before every ungraded one whatever the sort,
// so the cards at the top have a grade and reasoning. Ties (including two papers
// both missing the value) go to the higher grade. Dataset papers have no grade,
// so neither rule changes their order.
function dateKey(paper) {
  return paper.publication_date || (paper.year ? String(paper.year) : null)
}

const SORT_KEYS = {
  date: dateKey,
  citations: (p) => p.citation_count ?? null,
  score: (p) => p.score ?? null,
}

function compareKeys(ka, kb, sign) {
  if (ka === null && kb === null) return 0
  if (ka === null) return 1
  if (kb === null) return -1
  return ka < kb ? -sign : ka > kb ? sign : 0
}

export function sortPapers(papers, sort) {
  const [field, direction] = sort.split('-')
  const sign = direction === 'asc' ? 1 : -1
  const key = SORT_KEYS[field] ?? dateKey
  const ungraded = (p) => (SORT_KEYS.score(p) === null ? 1 : 0)
  return [...papers].sort(
    (a, b) =>
      ungraded(a) - ungraded(b) ||
      compareKeys(key(a), key(b), sign) ||
      compareKeys(SORT_KEYS.score(a), SORT_KEYS.score(b), -1),
  )
}
