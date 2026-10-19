/**
 * The Topic workspace intelligence view renders the Situations section - #60.
 *
 * A component nothing renders is invisible however well it is tested, so this
 * drives the view the Topic workspace mounts and looks for the section in it.
 */
import { describe, it, expect, vi } from 'vitest'
import { render, screen, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { IntelligenceView } from '../../components/intelligence/IntelligenceView'
import situationsFixture from '../fixtures/situations.json'

vi.mock('../../contexts/provenance', () => ({
  useProvenance: () => ({ push: vi.fn() }),
}))

vi.mock('../../api/intelligence', () => ({
  intelligenceApi: {
    topicIntelligence: vi.fn().mockResolvedValue({
      signals: [],
      clusters: [],
      identifiers: [],
      locations: [],
      source_health: [],
      stats: { total_clusters: 0 },
    }),
  },
}))

const mockList = vi.fn()
vi.mock('../../api/situations', async () => {
  const actual = await vi.importActual<typeof import('../../api/situations')>('../../api/situations')
  return { ...actual, situationsApi: { list: (...args: unknown[]) => mockList(...args) } }
})

// Sections with their own queries, irrelevant here.
vi.mock('../../components/intelligence/SentimentTimeline', () => ({ SentimentTimeline: () => null }))
vi.mock('../../components/intelligence/RecentContent', () => ({ RecentContent: () => null }))

describe('IntelligenceView', () => {
  it('renders the Situations of the Topic it is showing', async () => {
    mockList.mockResolvedValue(situationsFixture)
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })

    render(
      <QueryClientProvider client={client}>
        <MemoryRouter>
          <IntelligenceView topicId="topic-youth-grievance" />
        </MemoryRouter>
      </QueryClientProvider>,
    )

    const section = await screen.findByRole('region', { name: 'Situations' })
    expect(await within(section).findByText('15 independent sources')).toBeInTheDocument()
    expect(mockList).toHaveBeenCalledWith('topic-youth-grievance')
  })
})
