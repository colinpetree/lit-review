// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import PaperFilterBar from './PaperFilterBar'
import { EMPTY_PAPER_FILTER } from '../lib/paperFilter'

afterEach(cleanup)
// jsdom has no layout, so the list's keep-the-highlighted-row-in-view call does not exist there.
Element.prototype.scrollIntoView ??= () => {}

function open(props) {
  const onChange = vi.fn()
  render(<PaperFilterBar filter={EMPTY_PAPER_FILTER} onChange={onChange} shown={1} total={1} {...props} />)
  fireEvent.click(screen.getByRole('button', { name: /Filters/ }))
  return onChange
}

const sourcePicker = () => within(screen.getByText('Paper source').parentElement).getByRole('combobox')

describe('PaperFilterBar source filter', () => {
  it('is offered when the papers come from two or more sources', () => {
    const onChange = open({ sources: ['pubmed', 'openalex'] })
    fireEvent.click(sourcePicker())
    const options = screen.getAllByRole('option').map((o) => o.textContent)
    expect(options).toEqual(expect.arrayContaining(['All', 'PubMed', 'OpenAlex']))
    fireEvent.click(within(screen.getByRole('option', { name: /PubMed/ })).getByText('PubMed'))
    expect(onChange).toHaveBeenCalledWith({ ...EMPTY_PAPER_FILTER, source: 'pubmed' })
  })

  it('is not offered with one source or none', () => {
    open({ sources: ['openalex'] })
    expect(screen.queryByText('Paper source')).toBeNull()
    cleanup()
    open({})
    expect(screen.queryByText('Paper source')).toBeNull()
  })

  it('stays, with the chosen source listed, when no paper has that source any more', () => {
    open({ sources: ['openalex'], filter: { ...EMPTY_PAPER_FILTER, source: 'pubmed' } })
    fireEvent.click(sourcePicker())
    expect(screen.getAllByRole('option').map((o) => o.textContent)).toEqual(['All', 'PubMed', 'OpenAlex'])
  })
})
