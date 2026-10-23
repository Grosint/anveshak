/**
 * Settings > Sources must cost a constant number of requests (#76).
 *
 * The API rate-limits each analyst to 120 requests a minute. A request per
 * source spent most of that budget on one tab, and the pages opened next
 * got HTTP 429. The HTTP client is stubbed here, below sourcesApi, so the
 * test counts what the browser would actually send.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import SourceManager from '../../pages/SourceManager'
import { makeSource } from '../factories'
import type { Source } from '../../api/sources'

const mockApiGet = vi.hoisted(() => vi.fn())

vi.mock('../../api/client', () => ({
  default: { get: mockApiGet, post: vi.fn(), patch: vi.fn(), delete: vi.fn() },
}))

function renderSourceManager(
  queryClient = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } }),
) {
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter>
        <SourceManager embedded />
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

function serveSources(items: Source[]) {
  mockApiGet.mockImplementation((url: string) => {
    if (url === '/api/v1/sources') {
      return Promise.resolve({ data: { items, total: items.length, offset: 0, limit: 50 } })
    }
    if (url === '/api/v1/topics') return Promise.resolve({ data: [] })
    return Promise.reject(new Error(`unexpected GET ${url}`))
  })
}

async function requestsToOpen(sourceCount: number): Promise<string[]> {
  mockApiGet.mockReset()
  const items = Array.from({ length: sourceCount }, (_, i) =>
    makeSource({ id: `src-${i}`, name: `Source ${i}` }),
  )
  serveSources(items)
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } })
  const { unmount } = renderSourceManager(queryClient)
  await waitFor(() => expect(screen.getByText(`Source ${sourceCount - 1}`)).toBeInTheDocument())
  // Per-row queries start once the list renders; count only after they settle.
  await waitFor(() => expect(queryClient.isFetching()).toBe(0))
  const urls = mockApiGet.mock.calls.map((c) => c[0] as string)
  unmount()
  return urls
}

describe('Settings > Sources request count', () => {
  beforeEach(() => {
    mockApiGet.mockReset()
  })

  it('does not grow with the number of sources', async () => {
    const forTwo = await requestsToOpen(2)
    const forFifty = await requestsToOpen(50)

    expect(forFifty).toEqual(forTwo)
    expect(forFifty.every((url) => !url.includes('report-warnings'))).toBe(true)
  })

  it('shows the warning count the source list carries', async () => {
    serveSources([
      makeSource({ id: 'src-a', name: 'Source Alpha', report_warning_count: 3 }),
      makeSource({ id: 'src-b', name: 'Source Beta', report_warning_count: 0 }),
    ])

    renderSourceManager()

    await waitFor(() => expect(screen.getByText('⚠ 3')).toBeInTheDocument())
    expect(screen.getAllByText(/^⚠ \d+$/)).toHaveLength(1)
  })
})
