/**
 * RecentContent card text - issue #77.
 *
 * Most RSS items carry no title, only clean_text. The card rendered the title
 * alone, so those items showed a source badge and a timestamp over an empty
 * body. The card must always say something.
 */
import { describe, it, expect, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { RecentContent } from '../../components/intelligence/RecentContent'
import { contentApi } from '../../api/content'
import { makeContentItem } from '../factories'

vi.mock('../../api/content', () => ({
  contentApi: { list: vi.fn() },
}))

function wrapper({ children }: { children: React.ReactNode }) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } })
  return <QueryClientProvider client={qc}>{children}</QueryClientProvider>
}

describe('RecentContent card text', () => {
  it('shows the text when the item has no title', async () => {
    vi.mocked(contentApi.list).mockResolvedValue([
      makeContentItem({ title: null, clean_text: 'Ministry announces scheme', source_name: 'Press Information Bureau' }),
    ])

    render(<RecentContent topicId="t1" onSelectContent={vi.fn()} />, { wrapper })

    await waitFor(() => expect(screen.getByText('Ministry announces scheme')).toBeInTheDocument())
  })

  it('says no text was extracted when the item has neither title nor text', async () => {
    vi.mocked(contentApi.list).mockResolvedValue([makeContentItem({ title: null, clean_text: '' })])

    render(<RecentContent topicId="t1" onSelectContent={vi.fn()} />, { wrapper })

    await waitFor(() => expect(screen.getByText('No text extracted')).toBeInTheDocument())
  })
  it('labels the breadcrumb with the text when the item has no title', async () => {
    vi.mocked(contentApi.list).mockResolvedValue([
      makeContentItem({ id: 'ci-9', title: null, clean_text: 'Ministry announces scheme' }),
    ])
    const onSelect = vi.fn()

    render(<RecentContent topicId="t1" onSelectContent={onSelect} />, { wrapper })
    fireEvent.click(await screen.findByText('Ministry announces scheme'))

    expect(onSelect).toHaveBeenCalledWith('ci-9', 'Ministry announces scheme')
  })
})
