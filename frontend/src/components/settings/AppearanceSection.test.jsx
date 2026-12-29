// @vitest-environment jsdom
import { afterEach, expect, it } from 'vitest'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import AppearanceSection from './AppearanceSection'

// jsdom has no layout, so no scrollIntoView, which the pick list calls when it opens.
Element.prototype.scrollIntoView ??= () => {}

afterEach(() => {
  cleanup()
  localStorage.clear()
  document.documentElement.removeAttribute('data-text-size')
})

it('choosing a text size applies it, saves it and shows it', () => {
  render(<AppearanceSection />)
  fireEvent.click(screen.getByDisplayValue('Standard'))
  fireEvent.click(screen.getByText('Extra large'))
  expect(document.documentElement.getAttribute('data-text-size')).toBe('xlarge')
  expect(localStorage.getItem('text-size')).toBe('xlarge')
  expect(screen.getByDisplayValue('Extra large')).toBeTruthy()
})
