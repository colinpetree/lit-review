import { useEffect, useState } from 'react'

const reducedMotion = () => window.matchMedia?.('(prefers-reduced-motion: reduce)').matches ?? false

// `text` as if it were being typed. It arrives in jumps (one per look at the server), so each frame shows a
// little more of it, faster the further behind it is. `textKey` says which text it is: another one starts
// from the beginning. All of it at once for someone who asked their system for less motion.
export function useTypedText(text, textKey) {
  const [typed, setTyped] = useState({ key: textKey, length: 0 })
  const length = typed.key === textKey ? Math.min(typed.length, text.length) : 0
  const still = reducedMotion()

  useEffect(() => {
    if (still || length >= text.length) return undefined
    const frame = requestAnimationFrame(() =>
      setTyped({ key: textKey, length: length + Math.max(1, Math.ceil((text.length - length) / 20)) }),
    )
    return () => cancelAnimationFrame(frame)
  }, [still, length, text, textKey])

  return still ? text : text.slice(0, length)
}
