// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { SETTLE_MS, startFocusOn } from './startFocus'

let link, main, field, stop

beforeEach(() => {
  vi.useFakeTimers()
  document.body.innerHTML = '<a href="/">Title</a><main tabindex="-1"><input></main>'
  link = document.querySelector('a')
  main = document.querySelector('main')
  field = document.querySelector('input')
  stop = () => {}
})
afterEach(() => {
  stop()
  vi.restoreAllMocks()
  vi.useRealTimers()
})

// What WebView2 does: the focus leaves for nowhere, then lands on the first link.
const forcedMove = () => {
  document.activeElement.blur()
  link.focus()
}

describe('startFocusOn', () => {
  it('starts on the page area and undoes the one move WebView2 makes', () => {
    stop = startFocusOn(main)
    expect(document.activeElement).toBe(main)
    forcedMove()
    expect(document.activeElement).toBe(main)
    forcedMove()
    expect(document.activeElement).toBe(link)
  })

  it('waits for a window that opens hidden, however long that takes', () => {
    vi.spyOn(document, 'hasFocus').mockReturnValue(false)
    stop = startFocusOn(main)
    vi.advanceTimersByTime(60_000)
    window.dispatchEvent(new Event('focus'))
    forcedMove()
    expect(document.activeElement).toBe(main)
  })

  it('leaves a move from another element alone', () => {
    stop = startFocusOn(main)
    link.focus()
    expect(document.activeElement).toBe(link)
  })

  it.each(['keydown', 'pointerdown'])('leaves everything alone after a %s', (type) => {
    stop = startFocusOn(main)
    document.dispatchEvent(new Event(type))
    forcedMove()
    expect(document.activeElement).toBe(link)
  })

  it('leaves everything alone once the window has settled', () => {
    vi.spyOn(document, 'hasFocus').mockReturnValue(true)
    stop = startFocusOn(main)
    vi.advanceTimersByTime(SETTLE_MS + 1)
    forcedMove()
    expect(document.activeElement).toBe(link)
  })

  it('does not take focus from a field that already has it', () => {
    field.focus()
    stop = startFocusOn(main)
    expect(document.activeElement).toBe(field)
  })
})
