// @vitest-environment jsdom
import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import LiveGradingPanel from './LiveGradingPanel'
import { createWriting } from '../lib/useLiveGrades'

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

const papers = [1, 2, 3, 4, 5].map((id) => ({ id, title: `Paper ${id}` }))
const grade = (id, score = 70 + id) => ({ id, score, rationale: 'r' })
const show = ({ grades = [], writing = null }, props) =>
  render(<LiveGradingPanel label="Grading papers…" live={{ grades, writing: createWriting(writing) }} papers={papers} {...props} />)

describe('LiveGradingPanel', () => {
  it('types out the reasoning for the paper being judged', async () => {
    show({ writing: { id: 2, text: 'This paper measures regrowth.' } })
    expect(screen.getByText('Paper 2')).toBeTruthy()
    expect(screen.queryByText('This paper measures regrowth.')).toBeNull()
    expect(await screen.findByText('This paper measures regrowth.')).toBeTruthy()
  })

  it('shows the text at once to someone who asked for less motion', () => {
    vi.stubGlobal('matchMedia', () => ({ matches: true }))
    show({ writing: { id: 2, text: 'This paper measures regrowth.' } })
    expect(screen.getByText('This paper measures regrowth.')).toBeTruthy()
  })

  it('keeps the last paper up in the moment between two papers', async () => {
    show({ grades: [grade(1), { ...grade(2), rationale: 'It overlaps in part.' }] })
    expect(screen.queryByText('Reading the next papers…')).toBeNull()
    expect(await screen.findByText('It overlaps in part.')).toBeTruthy()
  })

  it('lists the last three grades, newest first', () => {
    show({ grades: [grade(1), grade(2), grade(3), grade(4), grade(5, null)] })
    expect(screen.getAllByRole('listitem').map((li) => li.textContent)).toEqual(['Paper 5No grade', 'Paper 474/100', 'Paper 373/100'])
  })

  it('says it is reading before the first words, and nothing about papers while waiting its turn', () => {
    const { unmount } = show({}, { note: 'Trying again in 5 seconds.' })
    expect(screen.getByText('Reading the next papers…')).toBeTruthy()
    expect(screen.getByText('Trying again in 5 seconds.')).toBeTruthy()
    unmount()
    show({}, { waiting: true })
    expect(screen.queryByText('Reading the next papers…')).toBeNull()
  })
})
