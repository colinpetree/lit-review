import { useEffect, useState } from 'react'

// Text size choice, kept per browser in localStorage and applied as a `data-text-size` attribute
// on <html> (none for standard). index.css turns it into the root font size, which everything
// sized in rem follows, on top of the automatic growth in a wide window. index.html runs the same
// check before first paint, so keep the two in sync.
export const TEXT_SIZES = ['standard', 'large', 'xlarge']
const KEY = 'text-size'

export function getTextSize() {
  try {
    const size = localStorage.getItem(KEY)
    return TEXT_SIZES.includes(size) ? size : 'standard'
  } catch {
    return 'standard'
  }
}

export function applyTextSize(size = getTextSize()) {
  if (size === 'standard') document.documentElement.removeAttribute('data-text-size')
  else document.documentElement.setAttribute('data-text-size', size)
}

export function setTextSize(size) {
  try {
    localStorage.setItem(KEY, size)
  } catch {
    // Storage unavailable: the choice still applies until reload.
  }
  applyTextSize(size)
}

// `rem` in px at the size showing now, for positions worked out in script.
export function remToPx(rem) {
  return rem * (parseFloat(getComputedStyle(document.documentElement).fontSize) || 16)
}

// Keeps the page in step with other tabs changing the choice. Mount once at the app root.
export function useTextSizeSync() {
  useEffect(() => {
    const onStorage = (e) => {
      if (e.key === KEY) applyTextSize()
    }
    window.addEventListener('storage', onStorage)
    return () => window.removeEventListener('storage', onStorage)
  }, [])
}

// Current choice plus a setter, for the Settings picker.
export function useTextSize() {
  // What the page shows, not what is stored: they differ when storage is blocked.
  const [size, setSize] = useState(() => document.documentElement.getAttribute('data-text-size') ?? 'standard')

  useEffect(() => {
    const onStorage = (e) => {
      if (e.key === KEY) setSize(getTextSize())
    }
    window.addEventListener('storage', onStorage)
    return () => window.removeEventListener('storage', onStorage)
  }, [])

  const choose = (next) => {
    setSize(next)
    setTextSize(next)
  }
  return [size, choose]
}
