// @vitest-environment jsdom
import { act, cleanup, renderHook } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { fetchJson } from './api'
import { LIVE_IDLE_MS, LIVE_POLL_MS, useLiveGrades } from './useLiveGrades'

vi.mock('./api', () => ({ fetchJson: vi.fn() }))

const grade = (id) => ({ id, score: 70, rationale: 'r' })
const batch = (n, ids, writing = null) => ({ active: true, batch: n, grades: ids.map(grade), writing })
const ENDED = { active: false, batch: null, grades: [], writing: null }

let reload, onEnd
beforeEach(() => {
  vi.useFakeTimers()
  reload = vi.fn(async () => true)
  onEnd = vi.fn()
})
afterEach(() => {
  cleanup()
  vi.useRealTimers()
  fetchJson.mockReset()
})

const start = (props = {}) =>
  renderHook((p) => useLiveGrades(p), { initialProps: { runId: 1, working: true, reload, onEnd, ...props } })
const tick = (ms = LIVE_POLL_MS) => act(() => vi.advanceTimersByTimeAsync(ms))
const ids = (hook) => hook.result.current.grades.map((g) => g.id)

describe('useLiveGrades', () => {
  it('follows the batch being written', async () => {
    fetchJson.mockResolvedValue(batch(1, [], { id: 5, text: 'This' }))
    const hook = start()
    await tick(0)
    expect(fetchJson).toHaveBeenCalledWith('/api/analysis-runs/1/live')
    expect(hook.result.current.writing.get()).toEqual({ id: 5, text: 'This' })
    fetchJson.mockResolvedValue(batch(1, [5], { id: 6, text: 'A' }))
    await tick()
    expect(ids(hook)).toEqual([5])
  })

  it('keeps a saved batch on screen until the run has been loaded again', async () => {
    fetchJson.mockResolvedValue(batch(1, [5]))
    const hook = start()
    await tick(0)
    let loaded
    reload.mockImplementation(() => new Promise((resolve) => (loaded = resolve)))
    fetchJson.mockResolvedValue(batch(2, [6]))
    await tick()
    expect(ids(hook)).toEqual([5, 6])
    await act(async () => loaded(true))
    expect(ids(hook)).toEqual([6])
  })

  it('tries the load again when it failed, still showing the grades', async () => {
    fetchJson.mockResolvedValue(batch(1, [5]))
    const hook = start()
    await tick(0)
    reload.mockResolvedValueOnce(false)
    fetchJson.mockResolvedValue(batch(2, []))
    await tick()
    expect(ids(hook)).toEqual([5])
    await tick()
    expect(ids(hook)).toEqual([])
  })

  it('takes back the grades of a reply that was thrown away', async () => {
    fetchJson.mockResolvedValue(batch(1, [5, 6]))
    const hook = start()
    await tick(0)
    fetchJson.mockResolvedValue(batch(1, []))
    await tick()
    expect(ids(hook)).toEqual([])
  })

  it('says once when the grading has ended, and loads the run', async () => {
    fetchJson.mockResolvedValue(batch(1, [5]))
    const hook = start()
    await tick(0)
    reload.mockClear()
    fetchJson.mockResolvedValue(ENDED)
    await tick()
    await tick(LIVE_IDLE_MS)
    expect(onEnd).toHaveBeenCalledTimes(1)
    expect(reload).toHaveBeenCalledTimes(1)
    expect(ids(hook)).toEqual([])
  })

  it('keeps what is showing when a look fails, and looks again', async () => {
    fetchJson.mockResolvedValue(batch(1, [5]))
    const hook = start()
    await tick(0)
    fetchJson.mockRejectedValueOnce(new Error('gone'))
    await tick()
    expect(ids(hook)).toEqual([5])
    fetchJson.mockResolvedValue(batch(1, [5, 6]))
    await tick(LIVE_IDLE_MS)
    expect(ids(hook)).toEqual([5, 6])
  })

  it('asks for nothing while nothing is being graded, and stops when grading does', async () => {
    const hook = start({ working: false })
    await tick(5000)
    expect(fetchJson).not.toHaveBeenCalled()
    fetchJson.mockResolvedValue(batch(1, [5]))
    hook.rerender({ runId: 1, working: true, reload, onEnd })
    await tick(0)
    hook.rerender({ runId: 1, working: false, reload, onEnd })
    fetchJson.mockClear()
    await tick(5000)
    expect(fetchJson).not.toHaveBeenCalled()
    expect(ids(hook)).toEqual([])
  })

  it('forgets the text of a run that ended before any grade, so resuming it does not show it again', async () => {
    fetchJson.mockResolvedValue(batch(1, [], { id: 6, text: 'Old text' }))
    const hook = start()
    await tick(0)
    hook.rerender({ runId: 1, working: false, reload, onEnd })
    await tick(0)
    expect(hook.result.current.active).toBe(false)
    expect(hook.result.current.writing.get()).toBeNull()
    fetchJson.mockResolvedValue(ENDED) // resumed, and waiting its turn
    hook.rerender({ runId: 1, working: true, reload, onEnd })
    await tick(5000)
    expect(hook.result.current.active).toBe(false)
    expect(hook.result.current.writing.get()).toBeNull()
  })

  it('keeps trying the last load after grading has ended, until it works or the page is left', async () => {
    fetchJson.mockResolvedValue(batch(1, [5]))
    const hook = start()
    await tick(0)
    reload.mockClear()
    reload.mockResolvedValueOnce(false).mockResolvedValueOnce(false)
    hook.rerender({ runId: 1, working: false, reload, onEnd })
    await tick(0)
    expect(ids(hook)).toEqual([5])
    await tick(10000)
    expect(ids(hook)).toEqual([])
    expect(reload).toHaveBeenCalledTimes(3)

    fetchJson.mockResolvedValue(batch(2, [6]))
    hook.rerender({ runId: 1, working: true, reload, onEnd })
    await tick(0)
    reload.mockResolvedValue(false)
    hook.rerender({ runId: 1, working: false, reload, onEnd })
    await tick(0)
    hook.unmount()
    reload.mockClear()
    await tick(60000)
    expect(reload).not.toHaveBeenCalled()
  })

  it('starts afresh on another run', async () => {
    fetchJson.mockResolvedValue(batch(1, [5]))
    const hook = start()
    await tick(0)
    fetchJson.mockResolvedValue(batch(9, []))
    hook.rerender({ runId: 2, working: true, reload, onEnd })
    await tick(0)
    expect(fetchJson).toHaveBeenLastCalledWith('/api/analysis-runs/2/live')
    expect(ids(hook)).toEqual([])
  })

  it('draws the page again only when a grade changes, not for each word', async () => {
    let draws = 0
    fetchJson.mockResolvedValue(batch(1, [5], { id: 6, text: 'A' }))
    const hook = renderHook(() => {
      draws += 1
      return useLiveGrades({ runId: 1, working: true, reload, onEnd })
    })
    await tick(0)
    const { grades } = hook.result.current
    const before = draws
    fetchJson.mockResolvedValue(batch(1, [5], { id: 6, text: 'A longer text' }))
    await tick()
    expect(hook.result.current.writing.get().text).toBe('A longer text')
    expect(hook.result.current.grades).toBe(grades)
    expect(draws).toBe(before)
    fetchJson.mockResolvedValue(batch(1, [5, 6]))
    await tick()
    expect(ids(hook)).toEqual([5, 6])
  })
})
