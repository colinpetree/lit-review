// @vitest-environment jsdom
import { act, cleanup, render, screen } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { fetchJson } from '../lib/api'
import RunResultsPage from './RunResultsPage'

vi.mock('../lib/api', () => ({ fetchJson: vi.fn(), postJson: vi.fn(), patchJson: vi.fn(), deleteJson: vi.fn() }))
const JOBS = { jobs: [], startJob: vi.fn(), refreshJobs: vi.fn(), stopJob: vi.fn(), resumeJob: vi.fn() }
vi.mock('../components/JobsProvider', () => ({ useJobs: () => JOBS }))

const paper = (id) => ({ id, title: `Paper ${id}`, authors: [], citation_count: 0 })
const graded = (id) => ({ ...paper(id), score: 70 + id, rationale: 'r' })
const run = (results, left) => ({
  id: 1, name: 'Run', grading_prompt: 'coral', datasets: [], ai_api: 'anthropic', ai_model: 'claude-haiku-4-5', cost: 0,
  status: 'running', state: 'running', job: { id: 9, status: 'running', progress: {} },
  results: results.map(graded), candidate_papers: left.map(paper), remaining: left.length,
})
const batch = (n, ids) => ({ active: true, batch: n, grades: ids.map((id) => ({ id, score: 70 + id, rationale: 'r' })), writing: null })

beforeEach(() => vi.useFakeTimers())
afterEach(() => {
  cleanup()
  vi.useRealTimers()
})

it('an older load that arrives late does not take saved grades off the page', async () => {
  const loads = []
  let live = batch(1, [1])
  fetchJson.mockImplementation((url) =>
    url.endsWith('/live') ? Promise.resolve(live) : new Promise((resolve) => loads.push(resolve)),
  )
  render(
    <MemoryRouter initialEntries={['/evaluations/1']}>
      <Routes>
        <Route path="/evaluations/:id" element={<RunResultsPage />} />
      </Routes>
    </MemoryRouter>,
  )
  await act(async () => loads.shift()(run([], [1, 2, 3])))
  await act(() => vi.advanceTimersByTimeAsync(400)) // the first look starts a load, before anything is saved
  live = batch(2, [])
  await act(() => vi.advanceTimersByTimeAsync(400)) // batch 1 is saved: another load starts
  expect(loads.length).toBe(2)
  await act(async () => loads[1](run([1], [2, 3])))
  await act(async () => loads[0](run([], [1, 2, 3])))
  expect(screen.getByText('71/100')).toBeTruthy()
  expect(screen.getByText(/1 done, 2 remaining/)).toBeTruthy()
})
