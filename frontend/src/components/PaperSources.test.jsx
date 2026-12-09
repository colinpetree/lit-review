// @vitest-environment jsdom
import { afterEach, describe, expect, it } from 'vitest'
import { cleanup, render } from '@testing-library/react'
import PaperSources from './PaperSources'

afterEach(cleanup)

describe('PaperSources', () => {
  it('names each source once, in the order sources are listed, with its logo', () => {
    const { container } = render(<PaperSources ids={['openalex', 'pubmed', 'openalex']} />)
    expect(container.textContent).toBe('PubMedOpenAlex')
    expect(container.querySelectorAll('svg')).toHaveLength(2)
  })

  it('shows an unknown source by its id, without a logo', () => {
    const { container } = render(<PaperSources ids={['arxiv']} />)
    expect(container.textContent).toBe('arxiv')
    expect(container.querySelector('svg')).toBeNull()
  })

  it('shows nothing when the sources are not known', () => {
    for (const ids of [undefined, null, []]) {
      const { container } = render(<PaperSources ids={ids} />)
      expect(container.innerHTML).toBe('')
      cleanup()
    }
  })
})
