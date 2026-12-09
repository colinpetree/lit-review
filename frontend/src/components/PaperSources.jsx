import { sortSourceIds, sourceIcon, sourceLabel } from '../lib/paperSources'

// The paper sources that found a paper (its `found_in`), each with its logo and name as in New
// Dataset's list, but small and faint so they do not draw the eye. Nothing when none are known
// (a dataset from before sources were recorded that searched several).
export default function PaperSources({ ids }) {
  if (!Array.isArray(ids) || ids.length === 0) return null
  return (
    <span className="inline-flex flex-wrap items-center gap-x-2 gap-y-0.5 text-xs text-gray-400 opacity-80">
      {sortSourceIds(ids).map((id) => {
        const Icon = sourceIcon(id)
        return (
          <span key={id} className="inline-flex items-center gap-1">
            {Icon ? <Icon size={12} className="shrink-0" /> : null}
            {sourceLabel(id)}
          </span>
        )
      })}
    </span>
  )
}
