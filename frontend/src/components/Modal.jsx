import { useEffect, useRef } from 'react'
import { createPortal } from 'react-dom'
import { X } from 'lucide-react'

// Centered dialog with a backdrop, an X in the top right, and Escape / backdrop
// click to close. While `busy` (a request in flight) it can't be dismissed.
// wide is for dialogs that hold a list or table.
// raised is for a dialog that can open while another dialog (Settings) is already up, and must be above it.
// closeOnBackdrop={false} is for dialogs with text fields, where a stray click
// outside would throw away what was typed. Otherwise a backdrop click only
// closes when the press started on the backdrop too, so dragging to select text
// and releasing outside the dialog doesn't close it.
// closeOnEscape={false} is for the same dialogs: only the X (or a button) closes them.
// scroll is for a tall form: the backdrop scrolls, not the dialog, so a dropdown inside the
// dialog can draw past its edge instead of being clipped by it.
// Escape closes only the last dialog in the page (a confirmation opened over a form, or Settings
// opened from a form, answers first).
// It is drawn in document.body, not where it is used: a menu in a table row (ListTable sets
// whitespace-nowrap on the whole table) would otherwise stop the dialog's text from wrapping. Being
// last in the body also keeps the page's dialogs in the order they were opened, which Escape relies on.
export default function Modal({ title, onClose, busy = false, closeOnBackdrop = true, wide = false, raised = false, scroll = false, closeOnEscape = true, children }) {
  const pressStartedOnBackdrop = useRef(false)
  const dialogRef = useRef(null)

  useEffect(() => {
    const onKey = (e) => {
      if (e.key !== 'Escape' || busy || !closeOnEscape) return
      const dialogs = document.querySelectorAll('[role="dialog"]')
      if (dialogs[dialogs.length - 1] === dialogRef.current) onClose()
    }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  }, [busy, closeOnEscape, onClose])

  return createPortal(
    <div
      className={`fixed inset-0 ${raised ? 'z-[60]' : 'z-50'} flex justify-center bg-black/40 px-4 ${
        scroll ? 'items-start overflow-y-auto py-[5vh]' : 'items-center'
      }`}
      onMouseDown={(e) => {
        pressStartedOnBackdrop.current = e.target === e.currentTarget
      }}
      onClick={(e) => {
        if (closeOnBackdrop && !busy && pressStartedOnBackdrop.current && e.target === e.currentTarget) onClose()
        pressStartedOnBackdrop.current = false
      }}
    >
      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        className={`relative w-full whitespace-normal break-words rounded-lg bg-surface p-6 text-left shadow-xl ${wide ? 'max-w-2xl' : 'max-w-md'} ${
          scroll ? 'my-auto' : ''
        }`}
        onClick={(e) => e.stopPropagation()}
      >
        <button
          type="button"
          aria-label="Close"
          onClick={onClose}
          disabled={busy}
          className="absolute right-3 top-3 rounded p-1 text-gray-400 hover:bg-gray-100 hover:text-gray-600 disabled:opacity-50"
        >
          <X size={18} />
        </button>
        <h2 className="pr-8 text-lg font-semibold text-gray-800">{title}</h2>
        {children}
      </div>
    </div>,
    document.body,
  )
}
