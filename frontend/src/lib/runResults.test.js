import { describe, expect, it } from 'vitest'
import { mergeRunResults, overlayLiveGrades } from './runResults'

describe('mergeRunResults', () => {
  it('keeps unscored papers, lets scored ones replace their candidate, and sorts by score', () => {
    const run = {
      candidate_papers: [{ id: 1 }, { id: 2 }, { id: 3 }],
      results: [
        { id: 2, score: 40 },
        { id: 3, score: 90 },
      ],
    }
    const merged = mergeRunResults(run)
    expect(merged.results.map((p) => p.id)).toEqual([3, 2, 1])
    expect(merged.results[2].score).toBeUndefined()
  })
})

describe('overlayLiveGrades', () => {
  const papers = [{ id: 1, title: 'A' }, { id: 2, score: 40, rationale: 'saved' }, { id: 3 }]

  it('puts a live grade on an ungraded paper only, and marks it as not saved', () => {
    const shown = overlayLiveGrades(papers, [
      { id: 1, score: 90, rationale: 'live' },
      { id: 2, score: 5, rationale: 'live' },
      { id: 99, score: 5, rationale: 'live' },
    ])
    expect(shown[0]).toEqual({ id: 1, title: 'A', score: 90, rationale: 'live', provisional: true })
    expect(shown.slice(1)).toEqual(papers.slice(1))
  })

  it('keeps the same list when there is nothing to add', () => {
    expect(overlayLiveGrades(papers, [])).toBe(papers)
  })
})
