/**
 * ContentCard timestamp — issue #49.
 *
 * The feed filters on publication time, so a card that still reads "6 months
 * ago" from capture time tells the analyst the filter did nothing. The card
 * leads with the timestamp the filter acted on and says which one it is.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, screen } from '@testing-library/react'
import { ContentCard } from '../../components/content/ContentCard'
import { makeContentItem } from '../factories'

vi.mock('../../api/vision', () => ({
  visionApi: { analyseVideo: vi.fn() },
}))

beforeEach(() => {
  vi.useFakeTimers()
  vi.setSystemTime(new Date('2026-09-11T12:00:00Z'))
})

afterEach(() => {
  vi.useRealTimers()
})

describe('ContentCard timestamp', () => {
  it('leads with publication time when the platform gave one', () => {
    const item = makeContentItem({
      captured_at: '2026-09-10T09:00:00Z',
      published_at: '2026-03-04T09:00:00Z',
    })

    render(<ContentCard item={item} onClick={vi.fn()} />)

    expect(screen.getByText(/Published 6 months ago/)).toBeInTheDocument()
  })

  it('says Collected when publication time is unknown', () => {
    const item = makeContentItem({ captured_at: '2026-09-10T09:00:00Z', published_at: null })

    render(<ContentCard item={item} onClick={vi.fn()} />)

    expect(screen.getByText(/Collected 1 day ago/)).toBeInTheDocument()
  })

  it('keeps capture time reachable on the publication-time card', () => {
    const item = makeContentItem({
      captured_at: '2026-09-10T09:00:00Z',
      published_at: '2026-03-04T09:00:00Z',
    })

    render(<ContentCard item={item} onClick={vi.fn()} />)

    expect(screen.getByText(/Published/)).toHaveAttribute('title', expect.stringContaining('Collected'))
  })
})

describe('ContentCard source link', () => {
  it('links to an http source', () => {
    render(<ContentCard item={makeContentItem({ url: 'https://example.com/post' })} onClick={vi.fn()} />)

    expect(screen.getByRole('link', { name: /Open source/ })).toHaveAttribute(
      'href',
      'https://example.com/post',
    )
  })

  it('never puts a scraped javascript: URL into a link', () => {
    render(<ContentCard item={makeContentItem({ url: 'javascript:alert(1)' })} onClick={vi.fn()} />)

    expect(screen.queryByRole('link', { name: /Open source/ })).not.toBeInTheDocument()
    expect(document.querySelector('a[href^="javascript"]')).toBeNull()
  })
})

describe('ContentCard text (issue #77)', () => {
  it('says no text was extracted when the item has neither title nor text', () => {
    const item = makeContentItem({ title: null, clean_text: '' })

    render(<ContentCard item={item} onClick={vi.fn()} />)

    expect(screen.getByText('No text extracted')).toBeInTheDocument()
  })
})

describe('ContentCard hidden item', () => {
  it('says an item is hidden and which rule hid it', () => {
    const item = makeContentItem({ content_quality: 'low_quality', quality_gate: 'unique_ratio' })

    render(<ContentCard item={item} onClick={vi.fn()} />)

    expect(screen.getByText('Hidden: repeated words')).toBeInTheDocument()
  })

  it('shows no hidden badge on a usable item', () => {
    const item = makeContentItem({ content_quality: 'good', quality_gate: 'passed' })

    render(<ContentCard item={item} onClick={vi.fn()} />)

    expect(screen.queryByText(/^Hidden:/)).not.toBeInTheDocument()
  })
})
