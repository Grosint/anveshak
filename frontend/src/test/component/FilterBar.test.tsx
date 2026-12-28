/**
 * FilterBar "Show hidden" toggle (ADR 0011).
 *
 * Items the quality verdict hides are left out of the feed. The analyst can
 * ask for them, and each then carries the gate that hid it.
 */
import { describe, it, expect, vi } from 'vitest'
import { render, screen, fireEvent } from '@testing-library/react'
import { FilterBar } from '../../components/content/FilterBar'

function renderBar(filters = {}) {
  const onChange = vi.fn()
  render(
    <FilterBar filters={filters} onChange={onChange} clusterView={false} onToggleCluster={vi.fn()} />,
  )
  return onChange
}

describe('FilterBar show hidden', () => {
  it('is off by default and turns hidden items on', () => {
    const onChange = renderBar()
    const toggle = screen.getByRole('checkbox', { name: 'Show hidden items' })

    expect(toggle).not.toBeChecked()
    fireEvent.click(toggle)

    expect(onChange).toHaveBeenCalledWith({ include_low_quality: true })
  })

  it('turns hidden items off again and counts as a filter to clear', () => {
    const onChange = renderBar({ include_low_quality: true })

    fireEvent.click(screen.getByRole('checkbox', { name: 'Show hidden items' }))
    expect(onChange).toHaveBeenCalledWith({ include_low_quality: undefined })

    expect(screen.getByRole('button', { name: 'Clear all filters' })).toBeInTheDocument()
  })
})
