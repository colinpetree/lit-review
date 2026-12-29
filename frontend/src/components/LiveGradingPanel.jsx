import { Card } from './ui'
import { ScoreBadge } from './PaperCard'
import { StageIndicator } from './Spinner'
import { useWriting } from '../lib/useLiveGrades'
import { useTypedText } from '../lib/useTypedText'

const RECENT = 3

// What the AI is doing right now, above the results: the paper it is judging, with its reasoning as it is
// written, and the last few grades. `live` is from useLiveGrades and `papers` the run's papers, for titles.
// Not a live region: a screen reader would be read every word as it is typed. The label (how many are done)
// is an ordinary line anyone can go to.
export default function LiveGradingPanel({ label, note, live, papers, waiting = false }) {
  const titles = new Map(papers.map((p) => [p.id, p.title]))
  const { grades } = live
  // Between two papers of a batch nothing is being written for a moment: the last one stays up.
  const last = grades[grades.length - 1]
  const writing = useWriting(live.writing) ?? (last ? { id: last.id, text: last.rationale } : null)
  const text = useTypedText(writing?.text ?? '', writing?.id)
  const recent = grades.slice(-RECENT).reverse()

  return (
    <Card className="mt-4 flex flex-col gap-4">
      <div className="flex flex-col gap-1">
        <StageIndicator label={label} />
        {note ? <p className="text-xs text-gray-400 [overflow-wrap:anywhere]">{note}</p> : null}
      </div>

      {waiting ? null : (
        // A steady height, so the results below do not move up and down with every sentence.
        <div className="min-h-32 rounded-md bg-gray-100 px-3 py-2">
          {writing ? (
            <>
              <p className="text-sm font-medium text-gray-800">{titles.get(writing.id) ?? 'Paper'}</p>
              <p className="mt-1 text-sm text-gray-700 [overflow-wrap:anywhere]">
                {text}
                <span aria-hidden="true" className="typing-caret" />
              </p>
            </>
          ) : (
            <p className="text-sm text-gray-500">Reading the next papers…</p>
          )}
        </div>
      )}

      {recent.length ? (
        <div className="flex flex-col gap-1.5">
          <p className="text-sm font-medium text-gray-500">Just graded</p>
          <ul className="flex flex-col gap-1.5">
            {recent.map((grade) => (
              <li key={grade.id} className="flex items-center justify-between gap-4">
                <span className="min-w-0 truncate text-sm text-gray-800">{titles.get(grade.id) ?? 'Paper'}</span>
                {grade.score == null ? (
                  <span className="shrink-0 text-xs text-gray-500">No grade</span>
                ) : (
                  <ScoreBadge score={grade.score} />
                )}
              </li>
            ))}
          </ul>
        </div>
      ) : null}
    </Card>
  )
}
