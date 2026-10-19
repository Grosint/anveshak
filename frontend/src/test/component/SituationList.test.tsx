/**
 * Situation list - issues #60, #62, #63.
 *
 * Rendered against the list route's real response: both fixtures are written
 * by tests/integration/test_situation_binding_pipeline.py, one after it binds
 * the Youth Grievance clusters and one after it names and renames them, so
 * this test cannot stay green against a payload the server no longer produces.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { SituationList } from '../../components/intelligence/SituationList'
import situationsFixture from '../fixtures/situations.json'
import namedFixture from '../fixtures/situations_named.json'

const mockList = vi.fn()
const mockRename = vi.fn()
vi.mock('../../api/situations', async () => {
  const actual = await vi.importActual<typeof import('../../api/situations')>('../../api/situations')
  return {
    ...actual,
    situationsApi: {
      list: (...args: unknown[]) => mockList(...args),
      rename: (...args: unknown[]) => mockRename(...args),
    },
  }
})

function renderList(topicId = 'topic-youth-grievance', onSelectNarrative?: (n: unknown) => void) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <SituationList topicId={topicId} onSelectNarrative={onSelectNarrative} />
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

describe('SituationList', () => {
  beforeEach(() => {
    mockList.mockReset()
    mockRename.mockReset()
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
    mockList.mockResolvedValue(namedFixture)
    renderList()

    expect(
      await screen.findByRole('heading', {
        name: 'Campus reading circles harden into a dated public call',
      }),
    ).toBeInTheDocument()
    expect(screen.queryByText('Unnamed Situation')).not.toBeInTheDocument()
  })

  it('shows what a Situation used to be called', async () => {
    mockList.mockResolvedValue(namedFixture)
    renderList()

    const former = await screen.findByRole('list', { name: 'Former names' })
    expect(within(former).getAllByRole('listitem').map((li) => li.textContent)).toEqual([
      'Campus reading circles converge on a shared fund',
    ])
  })

  it('shows no former names for a Situation that has only had one', async () => {
    mockList.mockResolvedValue([{ ...namedFixture[0], former_names: [] }])
    renderList()

    await screen.findByRole('heading', {
      name: 'Campus reading circles harden into a dated public call',
    })
    expect(screen.queryByRole('list', { name: 'Former names' })).not.toBeInTheDocument()
  })

  it('asks the worker for a new name and says the request is queued', async () => {
    mockList.mockResolvedValue(namedFixture)
    mockRename.mockResolvedValue(undefined)
    renderList()

    fireEvent.click(await screen.findByRole('button', { name: 'Rename' }))

    expect(await screen.findByText(/New name requested/)).toBeInTheDocument()
    expect(mockRename).toHaveBeenCalledWith('topic-youth-grievance', 'situation-1')
    expect(screen.getByText('Campus reading circles harden into a dated public call')).toBeInTheDocument()
  })

  it('offers to name an unnamed Situation now', async () => {
    mockList.mockResolvedValue(situationsFixture)
    mockRename.mockResolvedValue(undefined)
    renderList()

    fireEvent.click(await screen.findByRole('button', { name: 'Name now' }))

    expect(await screen.findByText(/New name requested/)).toBeInTheDocument()
    expect(mockRename).toHaveBeenCalledWith('topic-youth-grievance', 'situation-1')
  })

  it('says so when a new name cannot be requested', async () => {
    mockList.mockResolvedValue(namedFixture)
    mockRename.mockRejectedValue(new Error('403'))
    renderList()

    fireEvent.click(await screen.findByRole('button', { name: 'Rename' }))

    expect(await screen.findByText(/Could not request a new name/)).toBeInTheDocument()
  })

  it('links each Situation to its own page under the Topic', async () => {
    mockList.mockResolvedValue(namedFixture)
    renderList('topic-youth-grievance')

    const link = await screen.findByRole('link', {
      name: 'Campus reading circles harden into a dated public call',
    })
    expect(link).toHaveAttribute('href', '/topics/topic-youth-grievance/situations/situation-1')
  })

  it('links an unnamed Situation to its page too', async () => {
    mockList.mockResolvedValue(situationsFixture)
    renderList('topic-youth-grievance')

    expect(await screen.findByRole('link', { name: 'Unnamed Situation' })).toHaveAttribute(
      'href',
      '/topics/topic-youth-grievance/situations/situation-1',
    )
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
