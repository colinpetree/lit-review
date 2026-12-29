// How long after the window first gets focus a move is still taken for WebView2's own.
export const SETTLE_MS = 1000

// Starts keyboard focus on `main`, the page area, when the app opens. Returns a cleanup.
//
// The Windows app window (WebView2) hands focus to the page as it opens as if Tab had been pressed:
// a few milliseconds after the window is focused it moves to the first link, the sidebar's title,
// and the browser draws a focus ring on it. Focusing `main` first does not prevent that, so
// that one move is undone. It is told apart from a real one by coming from nowhere (a Tab press
// comes from the element that had focus), before any key or click, right after the first focus.
export function startFocusOn(main) {
  const active = document.activeElement
  // Something, such as a dialog's text box, already took focus.
  if (active !== document.body && active !== main) return () => {}
  main.focus({ preventScroll: true })

  // The app window loads its page while hidden, so the time runs from when it is first focused.
  let deadline = document.hasFocus() ? Date.now() + SETTLE_MS : Infinity
  const onWindowFocus = () => {
    if (deadline === Infinity) deadline = Date.now() + SETTLE_MS
  }
  const onFocusIn = (e) => {
    if (Date.now() > deadline) return stop()
    if (e.relatedTarget || main.contains(e.target)) return
    stop()
    main.focus({ preventScroll: true })
  }
  const stop = () => {
    window.removeEventListener('focus', onWindowFocus)
    document.removeEventListener('focusin', onFocusIn)
    document.removeEventListener('keydown', stop, true)
    document.removeEventListener('pointerdown', stop, true)
  }
  window.addEventListener('focus', onWindowFocus)
  document.addEventListener('focusin', onFocusIn)
  document.addEventListener('keydown', stop, true)
  document.addEventListener('pointerdown', stop, true)
  return stop
}
