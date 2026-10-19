/**
 * A Situation's own page - issues #63, #64.
 *
 * Rendered against the detail and evidence routes' real responses: both
 * fixtures are written by tests/integration/test_situation_detail_pipeline.py
 * after it seeds the Youth Grievance arc and binds it, so this test cannot
 * stay green against a payload the server no longer produces.
 *
 * The page is reached through App's own routes, so a route that is not
 * mounted fails here rather than rendering a blank workspace.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import type { ReactNode } from 'react'
import App from '../../App'
import detailFixture from '../fixtures/situation_detail.json'
import evidenceFixture from '../fixtures/situation_evidence.json'
import noCallFixture from '../fixtures/situation_detail_no_call.json'
import caseFixture from '../fixtures/case_from_situation.json'

const DETAIL_PATH = '/topics/topic-youth-grievance/situations/situation-1'

const mockDetail = vi.fn()
const mockEvidence = vi.fn()
const mockPromote = vi.fn()
vi.mock('../../api/situations', async () => {
  const actual = await vi.importActual<typeof import('../../api/situations')>('../../api/situations')
  return {
    ...actual,
    situationsApi: {
      detail: (...args: unknown[]) => mockDetail(...args),
      evidence: (...args: unknown[]) => mockEvidence(...args),
      promote: (...args: unknown[]) => mockPromote(...args),
    },
  }
})

// Where a promotion lands: the new Case's own page.
const mockGetCase = vi.fn()
vi.mock('../../api/trackers', async () => {
  const actual = await vi.importActual<typeof import('../../api/trackers')>('../../api/trackers')
  return { ...actual, trackersApi: { ...actual.trackersApi, get: (...args: unknown[]) => mockGetCase(...args) } }
})

vi.mock('../../contexts/auth', () => ({
  useAuth: () => ({ isAuthenticated: true, token: 'test-jwt', logout: vi.fn() }),
}))
vi.mock('../../contexts/WSContext', () => ({
  WSProvider: ({ children }: { children: ReactNode }) => children,
}))
// The shell's navigation and live status are not what this page is about.
vi.mock('../../components/ui/Layout', async () => {
  const { Outlet } = await import('react-router-dom')
  return { default: () => <Outlet /> }
})

function renderAt(path = DETAIL_PATH) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}>
        <App />
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

async function timelineEntries() {
  const list = await screen.findByRole('list', { name: 'Timeline entries' })
  return within(list).getAllByRole('listitem')
}

describe('SituationDetail', () => {
  beforeEach(() => {
    mockDetail.mockReset()
    mockEvidence.mockReset()
    mockPromote.mockReset()
    mockGetCase.mockReset()
  })

  it('is mounted at its own route under the Topic and asks for that Situation', async () => {
    mockDetail.mockResolvedValue(detailFixture)
    renderAt()

    expect(await screen.findByRole('heading', { name: 'Unnamed Situation' })).toBeInTheDocument()
    expect(mockDetail).toHaveBeenCalledWith('topic-youth-grievance', 'situation-1')
    expect(screen.getByRole('link', { name: /Topic workspace/ })).toHaveAttribute(
      'href',
      '/topics/topic-youth-grievance',
    )
  })

  it('shows the pooled independent source count and narrative count', async () => {
    mockDetail.mockResolvedValue(detailFixture)
    renderAt()

    expect(await screen.findByText('12 independent sources')).toBeInTheDocument()
    expect(screen.getByText('3 narratives')).toBeInTheDocument()
  })

  it('plots the entries in date order on Publication Time, inside the arc', async () => {
    // Reversed, so the order on screen is the page's, not the payload's.
    mockDetail.mockResolvedValue({ ...detailFixture, timeline: [...detailFixture.timeline].reverse() })
    renderAt()

    const days = (await timelineEntries()).map((li) => li.querySelector('time')?.textContent)
    expect(days[0]).toBe('19 May 2026')
    expect(days[days.length - 1]).toBe('30 Jul 2026')
    expect(days).toHaveLength(detailFixture.timeline.length)
    expect(days.filter((d) => d?.includes('Sept') || d?.includes('Sep'))).toEqual([])

    const stamps = (await timelineEntries()).map((li) => li.querySelector('time')?.getAttribute('dateTime') ?? '')
    expect(stamps).toEqual([...stamps].sort())
  })

  it('names the signal type behind each entry', async () => {
    mockDetail.mockResolvedValue(detailFixture)
    renderAt()

    const types = (await timelineEntries()).map(
      (li) => within(li).getByText(/convergence|mobilization/).textContent,
    )
    expect(types).toContain('mobilization call')
    expect(types).toContain('multi source convergence')
  })

  it('reports the items lacking a Publication Time as a footnote count', async () => {
    mockDetail.mockResolvedValue(detailFixture)
    renderAt()

    expect(await screen.findByRole('note')).toHaveTextContent(
      '2 items have no publication time and are not on the timeline.',
    )
  })

  it('shows no footnote when every item is dated', async () => {
    mockDetail.mockResolvedValue({ ...detailFixture, undated_item_count: 0, undated_signal_count: 0 })
    renderAt()

    await timelineEntries()
    expect(screen.queryByRole('note')).not.toBeInTheDocument()
  })

  it('shows the identifiers that bind on their own as one connected set', async () => {
    mockDetail.mockResolvedValue(detailFixture)
    renderAt()

    const set = await screen.findByRole('list', { name: 'Bind on their own' })
    const shown = within(set).getAllByRole('listitem').map((li) => li.textContent ?? '')
    expect(shown).toHaveLength(3)
    for (const value of ['cjpfund@okaxis', '+919876543210', '@cjp_official_updates']) {
      expect(shown.some((text) => text.includes(value))).toBe(true)
    }
  })

  it('keeps a shared news domain apart from the binding set', async () => {
    mockDetail.mockResolvedValue(detailFixture)
    renderAt()

    const also = await screen.findByRole('list', { name: 'Also shared' })
    expect(within(also).getByText('thehindu.com')).toBeInTheDocument()
    const binding = screen.getByRole('list', { name: 'Bind on their own' })
    expect(within(binding).queryByText('thehindu.com')).not.toBeInTheDocument()
  })

  it('says no identifier was found, without claiming a single narrative, when there are several', async () => {
    mockDetail.mockResolvedValue({ ...detailFixture, binding_identifiers: [] })
    renderAt()

    expect(await screen.findByText('No shared identifier was found across these narratives.')).toBeInTheDocument()
    expect(screen.queryByText(/single narrative/)).not.toBeInTheDocument()
  })

  it('says identifier detail is unavailable rather than showing an empty set', async () => {
    mockDetail.mockResolvedValue({ ...detailFixture, binding_identifiers: null })
    renderAt()

    expect(await screen.findByText(/Identifier detail is unavailable/)).toBeInTheDocument()
    expect(screen.queryByRole('list', { name: 'Bind on their own' })).not.toBeInTheDocument()
    expect(await timelineEntries()).toHaveLength(detailFixture.timeline.length)
  })

  it('opens the content items behind an entry with their sources and credibility', async () => {
    mockDetail.mockResolvedValue(detailFixture)
    mockEvidence.mockResolvedValue(evidenceFixture)
    renderAt()

    const call = (await timelineEntries()).find((li) => within(li).queryByText('mobilization call'))
    fireEvent.click(within(call!).getByRole('button'))

    expect(mockEvidence).toHaveBeenCalledWith('topic-youth-grievance', 'situation-1', 'signal-6')
    const items = within(await screen.findByRole('list', { name: 'Evidence items' })).getAllByRole(
      'listitem',
    )
    expect(items).toHaveLength(3)
    expect(items[0]).toHaveTextContent('Test Source situation detail 08')
    expect(items[0]).toHaveTextContent('Medium credibility 48')
    expect(within(items[0]).getByRole('link', { name: 'Post item-1' })).toHaveAttribute(
      'href',
      'https://example.com/item-1',
    )
    expect(items[2]).toHaveTextContent('No publication time')
    expect(screen.getByText('Published 10 Jul 2026')).toBeInTheDocument()
  })

  it('says so when the evidence cannot be loaded', async () => {
    mockDetail.mockResolvedValue(detailFixture)
    mockEvidence.mockRejectedValue(new Error('500'))
    renderAt()

    fireEvent.click(within((await timelineEntries())[0]).getByRole('button'))

    expect(await screen.findByText(/Could not load the evidence/)).toBeInTheDocument()
  })

  it('says a Situation was not found rather than rendering a blank page', async () => {
    mockDetail.mockRejectedValue({ response: { status: 404, data: { detail: 'Situation not found' } } })
    renderAt()

    expect(await screen.findByText(/This Situation was not found/)).toBeInTheDocument()
  })

  it('shows the Situation Phase as a badge', async () => {
    mockDetail.mockResolvedValue(detailFixture)
    renderAt()

    expect(await screen.findByLabelText('Situation phase')).toHaveTextContent('Quiet')
  })

  it('shows how many of its signals are still unacknowledged', async () => {
    mockDetail.mockResolvedValue(detailFixture)
    renderAt()

    expect(await screen.findByText('7 new signals')).toBeInTheDocument()
  })

  it('shows Warning Time and Observed For as separate figures against the stated date', async () => {
    mockDetail.mockResolvedValue(detailFixture)
    renderAt()

    const warning = await screen.findByRole('region', { name: 'Warning Time' })
    expect(within(warning).getByText('20 Jul 2026')).toBeInTheDocument()
    expect(within(warning).getByText('10 days')).toBeInTheDocument()
    expect(within(warning).getByText('62 days')).toBeInTheDocument()
    expect(warning).toHaveTextContent('First stated 10 Jul 2026')
  })

  it('renders no Warning Time field for a Situation with no mobilisation call', async () => {
    mockDetail.mockResolvedValue(noCallFixture)
    renderAt('/topics/topic-no-call/situations/situation-no-call')

    expect(await screen.findByLabelText('Situation phase')).toHaveTextContent('Quiet')
    expect(screen.queryByRole('region', { name: 'Warning Time' })).not.toBeInTheDocument()
    expect(screen.queryByText(/Warning Time/i)).not.toBeInTheDocument()
    expect(screen.queryByText('0 days')).not.toBeInTheDocument()
  })

  describe('promoting to a Case', () => {
    const named = { ...detailFixture, name: caseFixture.title }

    it('refuses an unnamed Situation and says why, rather than inventing a title', async () => {
      mockDetail.mockResolvedValue(detailFixture)
      renderAt()

      const promote = await screen.findByRole('button', { name: 'Promote to Case' })
      expect(promote).toBeDisabled()
      expect(screen.getByText(/can be promoted once it is named/)).toBeInTheDocument()
      fireEvent.click(promote)
      expect(mockPromote).not.toHaveBeenCalled()
    })

    it('calls the route and lands on the new Case', async () => {
      mockDetail.mockResolvedValue(named)
      mockPromote.mockResolvedValue(caseFixture)
      mockGetCase.mockResolvedValue(caseFixture)
      renderAt()

      fireEvent.click(await screen.findByRole('button', { name: 'Promote to Case' }))

      // The Situation page carries the same name, so the Case is known by its number.
      expect(await screen.findByText('TRK-2026-0001')).toBeInTheDocument()
      expect(mockPromote).toHaveBeenCalledWith('topic-youth-grievance', 'situation-1')
      expect(mockGetCase).toHaveBeenCalledWith('case-1')
      expect(screen.getByRole('link', { name: /Cases/ })).toHaveAttribute('href', '/cases')
      expect(screen.queryByRole('button', { name: 'Promote to Case' })).not.toBeInTheDocument()
    })

    it('shows why the API refused, and stays on the Situation', async () => {
      mockDetail.mockResolvedValue(named)
      mockPromote.mockRejectedValue({
        response: {
          status: 403,
          data: { detail: 'Insufficient permissions. Required role: analyst, admin' },
        },
      })
      renderAt()

      fireEvent.click(await screen.findByRole('button', { name: 'Promote to Case' }))

      expect(await screen.findByRole('alert')).toHaveTextContent('Insufficient permissions')
      expect(screen.getByRole('heading', { name: caseFixture.title })).toBeInTheDocument()
      expect(mockGetCase).not.toHaveBeenCalled()
    })
  })
})
