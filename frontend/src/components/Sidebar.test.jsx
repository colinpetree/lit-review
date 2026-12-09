// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'

vi.mock('./SettingsModalProvider', () => ({ useSettingsModal: () => ({ openSettings: () => {} }) }))
vi.mock('../lib/useCollapsedNav', () => ({ default: () => false }))

import Sidebar from './Sidebar'

afterEach(cleanup)

describe('Sidebar', () => {
  it('has Help above Settings, opening the introduction in a new tab', () => {
    render(
      <MemoryRouter>
        <Sidebar />
      </MemoryRouter>,
    )
    const help = screen.getByRole('link', { name: 'Help' })
    expect(help.getAttribute('href')).toBe('https://colinpetree.com/lit-review-introduction')
    expect(help.getAttribute('target')).toBe('_blank')
    expect(help.getAttribute('rel')).toContain('noopener')
    const settings = screen.getByRole('button', { name: 'Settings' })
    // Help comes first in the page, so it sits above Settings.
    expect(help.compareDocumentPosition(settings) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
  })
})
