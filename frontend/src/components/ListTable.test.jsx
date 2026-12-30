// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { createPortal } from 'react-dom'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { Cell, DataTable, ListRow, MenuCell } from './ListTable'

afterEach(() => {
  cleanup()
  vi.useRealTimers()
  vi.restoreAllMocks()
})

const columns = [{ label: 'Name' }, { label: '' }]

function renderTable(onMenu) {
  render(
    <MemoryRouter initialEntries={['/datasets']}>
      <Routes>
        <Route
          path="/datasets"
          element={
            <DataTable columns={columns}>
              <ListRow to="/datasets/7">
                <Cell column={columns[0]}>Graphene thermal transport</Cell>
                <MenuCell column={columns[1]}>
                  <button type="button" onClick={onMenu}>
                    More actions
                  </button>
                  <div role="dialog">A modal opened from the menu</div>
                </MenuCell>
              </ListRow>
            </DataTable>
          }
        />
        <Route path="/datasets/7" element={<p>Dataset page</p>} />
      </Routes>
    </MemoryRouter>,
  )
}

describe('list table rows', () => {
  it('a click anywhere on a row opens it', () => {
    renderTable(vi.fn())
    fireEvent.click(screen.getByText('Graphene thermal transport'))
    expect(screen.getByText('Dataset page')).toBeTruthy()
  })

  it('dragging to highlight text in a row does not open it, and a click on that text then does', () => {
    renderTable(vi.fn())
    const cell = screen.getByText('Graphene thermal transport')
    window.getSelection().selectAllChildren(cell)
    fireEvent.mouseDown(cell, { clientX: 10, clientY: 10 })
    fireEvent.click(cell, { clientX: 90, clientY: 10 })
    expect(screen.queryByText('Dataset page')).toBeNull()

    // Still highlighted when the click arrives: the browser clears it afterwards.
    fireEvent.mouseDown(cell, { clientX: 50, clientY: 10 })
    fireEvent.click(cell, { clientX: 51, clientY: 10 })
    expect(screen.getByText('Dataset page')).toBeTruthy()
  })

  it('the row menu, and anything opened from it, never opens the row', () => {
    const onMenu = vi.fn()
    renderTable(onMenu)
    fireEvent.click(screen.getByRole('button', { name: 'More actions' }))
    fireEvent.click(screen.getByText('A modal opened from the menu'))
    expect(onMenu).toHaveBeenCalledTimes(1)
    expect(screen.queryByText('Dataset page')).toBeNull()
  })

  it('draws nothing while there are no rows', () => {
    const { container } = render(<DataTable columns={columns}>{[]}</DataTable>)
    expect(container.innerHTML).toBe('')
  })

  it('scrolls at the edge only for the pointer over the table, not over a dialog a row opened', () => {
    vi.useFakeTimers()
    const frames = vi.spyOn(window, 'requestAnimationFrame').mockImplementation(() => 1)
    render(
      <DataTable columns={columns}>
        <tr>
          <td>Graphene thermal transport</td>
          <td>{createPortal(<div role="dialog">Delete this dataset?</div>, document.body)}</td>
        </tr>
      </DataTable>,
    )
    // jsdom lays nothing out: give the box a table wider than itself, at x 0 to 400.
    const box = screen.getByLabelText('Table, scrolls sideways')
    Object.defineProperty(box, 'scrollWidth', { value: 1000 })
    Object.defineProperty(box, 'clientWidth', { value: 400 })
    const rect = { left: 0, right: 400, top: 0, bottom: 100 }
    box.getBoundingClientRect = () => rect
    box.querySelector('table').getBoundingClientRect = () => rect

    const nearRightEdge = { clientX: 395, clientY: 50 }
    fireEvent.mouseMove(screen.getByText('Delete this dataset?'), nearRightEdge)
    vi.advanceTimersByTime(1000)
    expect(frames).not.toHaveBeenCalled()

    fireEvent.mouseMove(screen.getByText('Graphene thermal transport'), nearRightEdge)
    vi.advanceTimersByTime(1000)
    expect(frames).toHaveBeenCalled()
  })
})
