import { useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react'
import { fetchJson } from './api'

export const LIVE_POLL_MS = 400
// While the run waits its turn, or between looks at one that has just ended.
export const LIVE_IDLE_MS = 1000
const LAST_LOAD_MAX_MS = 30000

const NOTHING = { grades: [], active: false }

// The paper being judged now, {id, text}, or null. Kept apart from the grades because its text grows with
// every look: only the panel that shows it (useWriting) is drawn again then, not the whole list of papers.
export function createWriting(value = null) {
  const listeners = new Set()
  return {
    get: () => value,
    set(next) {
      if (next?.id === value?.id && next?.text === value?.text) return
      value = next
      listeners.forEach((listener) => listener())
    },
    subscribe(listener) {
      listeners.add(listener)
      return () => listeners.delete(listener)
    },
  }
}

export const useWriting = (writing) => useSyncExternalStore(writing.subscribe, writing.get)

const sameGrades = (a, b) =>
  a.length === b.length && a.every((g, i) => g.id === b[i].id && g.score === b[i].score && g.rationale === b[i].rationale)

// The grades of a run as the AI writes them, before each batch is saved: {grades, active, writing}, oldest
// grade first, whether the server is grading it, and `writing` (see above). Asked for while `working`.
// `grades` stays the same array until a grade changes.
//
// A new batch number means the last batch was saved, so the run is loaded again (`reload`, which answers
// whether it worked). The saved batch's grades stay here until a load that started after that has arrived:
// dropped any sooner, its papers would flick back to ungraded for a moment. `onEnd` is called when grading
// has ended on the server.
export function useLiveGrades({ runId, working, reload, onEnd }) {
  const [live, setLive] = useState(NOTHING)
  const shown = useRef(NOTHING) // what `live` was last set to
  const [writing] = useState(() => createWriting())
  const callbacks = useRef({ reload, onEnd })
  useEffect(() => {
    callbacks.current = { reload, onEnd }
  })
  // What is known between polls: the current batch, and grades already saved but not yet loaded.
  const known = useRef({ runId: null, batch: null, grades: [], held: [], writing: null })

  useEffect(() => {
    let stopped = false
    let timer = null
    if (known.current.runId !== runId) {
      known.current = { runId, batch: null, grades: [], held: [], writing: null }
      shown.current = NOTHING
      setLive(NOTHING)
      writing.set(null)
    }
    const state = known.current
    const show = () => {
      if (known.current !== state) return
      const current = new Set(state.grades.map((g) => g.id))
      const grades = [...state.held.filter((g) => !current.has(g.id)), ...state.grades]
      const active = state.batch !== null
      writing.set(state.writing)
      const same = sameGrades(shown.current.grades, grades)
      if (same && shown.current.active === active) return
      shown.current = { grades: same ? shown.current.grades : grades, active }
      setLive(shown.current)
    }
    // Load the run again, then let go of the grades that were waiting for it.
    const settle = async () => {
      state.owed = false
      const waiting = state.held
      if (await callbacks.current.reload()) state.held = state.held.filter((g) => !waiting.includes(g))
      else state.owed = true // tried again at the next look, or by `finish`
      show()
    }
    const moveOn = (batch, grades, current) => {
      state.held = [...state.held, ...state.grades]
      Object.assign(state, { batch, grades, writing: current })
    }

    if (!working) {
      if (state.batch !== null) moveOn(null, [], null)
      show() // nothing is being written any more, even if there are no grades to let go of
      // No more looks will come, so a load that fails is tried again from here, less and less often.
      const finish = async (delay) => {
        await settle()
        if (!stopped && state.owed) timer = setTimeout(() => finish(Math.min(delay * 2, LAST_LOAD_MAX_MS)), delay)
      }
      if (state.held.length) finish(LIVE_IDLE_MS)
      return () => {
        stopped = true
        clearTimeout(timer)
      }
    }

    const look = async () => {
      let delay = LIVE_IDLE_MS
      if (!document.hidden) {
        try {
          const data = await fetchJson(`/api/analysis-runs/${runId}/live`)
          if (stopped) return
          if (data.active) delay = LIVE_POLL_MS
          if (data.batch !== state.batch) {
            moveOn(data.batch, data.grades, data.writing)
            show()
            settle()
            if (!data.active) callbacks.current.onEnd?.()
          } else {
            Object.assign(state, { grades: data.grades, writing: data.writing })
            if (data.active) show()
            if (state.owed) settle()
          }
        } catch {
          // keep what is showing; the next look tries again
        }
      }
      if (!stopped) timer = setTimeout(look, delay)
    }
    look()
    return () => {
      stopped = true
      clearTimeout(timer)
    }
  }, [runId, working, writing])

  return useMemo(() => ({ ...live, writing }), [live, writing])
}
