/**
 * Situation list - issue #60.
 *
 * Rendered against the list route's real response: the fixture is written by
 * tests/integration/test_situation_binding_pipeline.py after it binds the
 * Youth Grievance clusters, so this test cannot stay green against a payload
 * the server no longer produces.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { SituationList } from '../../components/intelligence/SituationList'
import situationsFixture from '../fixtures/situations.json'

const mockList = vi.fn()
vi.mock('../../api/situations', async () => {
  const actual = await vi.importActual<typeof import('../../api/situations')>('../../api/situations')
  return {
    ...actual,
    situationsApi: { list: (...args: unknown[]) => mockList(...args) },
  }
})

function renderList(topicId = 'topic-youth-grievance', onSelectNarrative?: (n: unknown) => void) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={client}>
      <SituationList topicId={topicId} onSelectNarrative={onSelectNarrative} />
    </QueryClientProvider>,
  )
}

describe('SituationList', () => {
  beforeEach(() => {
    mockList.mockReset()
  })

  it('asks for the Situations of its own Topic', async () => {
    mockList.mockResolvedValue(situationsFixture)
    renderList('topic-42')

    await screen.findByText('Unnamed Situation')
    expect(mockList).toHaveBeenCalledWith('topic-42')
  })

  it('shows the pooled independent source count rather than a per-cluster one', async () => {
    mockList.mockResolvedValue(situationsFixture)
    renderList()

    expect(await screen.findByText('15 independent sources')).toBeInTheDocument()
    expect(screen.getByText('3 narratives')).toBeInTheDocument()
  })

  it('says a Situation is unnamed instead of borrowing a cluster label', async () => {
    mockList.mockResolvedValue(situationsFixture)
    renderList()

    expect(await screen.findByText('Unnamed Situation')).toBeInTheDocument()
    expect(screen.getByText(/Not named yet/)).toBeInTheDocument()
  })

  it('lists its member narratives as drill-down detail', async () => {
    mockList.mockResolvedValue(situationsFixture)
    renderList()

    const list = await screen.findByRole('list', { name: 'Narratives in this Situation' })
    expect(within(list).getAllByRole('button').map((b) => b.textContent)).toEqual([
      '↳Youth Grievance: cjp',
      '↳Student Grievance Movement Expansion',
      '↳Protests against education policy reforms',
    ])
  })

  it('opens a member narrative when clicked', async () => {
    mockList.mockResolvedValue(situationsFixture)
    const onSelect = vi.fn()
    renderList('topic-youth-grievance', onSelect)

    fireEvent.click(await screen.findByText('Student Grievance Movement Expansion'))

    expect(onSelect).toHaveBeenCalledWith(situationsFixture[0].narratives[1])
  })

  it('shows a name once one has been chosen', async () => {
    mockList.mockResolvedValue([
      { ...situationsFixture[0], name: 'Campus reading circles', named_at: '2026-07-30T09:00:00Z' },
    ])
    renderList()

    expect(await screen.findByText('Campus reading circles')).toBeInTheDocument()
    expect(screen.queryByText('Unnamed Situation')).not.toBeInTheDocument()
  })

  it('renders an explicit empty state for a Topic with no Situations', async () => {
    mockList.mockResolvedValue([])
    renderList()

    expect(await screen.findByText(/No Situations in this Topic yet/)).toBeInTheDocument()
  })

  it('says so when the list cannot be loaded', async () => {
    mockList.mockRejectedValue(new Error('500'))
    renderList()

    expect(await screen.findByText(/Could not load Situations/)).toBeInTheDocument()
  })
})
