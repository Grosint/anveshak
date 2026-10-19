/**
 * A Case promoted from a Situation - issue #65.
 *
 * Rendered against the Case and Case signals routes' real responses: both
 * fixtures are written by tests/integration/test_situation_detail_pipeline.py
 * after it promotes the Youth Grievance Situation, so the signals tab cannot
 * stay green against a payload the server no longer produces.
 *
 * The page is reached through App's own routes, so a route that is not
 * mounted fails here rather than rendering a blank page.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import type { ReactNode } from 'react'
import App from '../../App'
import caseFixture from '../fixtures/case_from_situation.json'
import signalsFixture from '../fixtures/case_from_situation_signals.json'

const mockGet = vi.fn()
const mockListSignals = vi.fn()
const mockListAuditLog = vi.fn()
vi.mock('../../api/trackers', async () => {
  const actual = await vi.importActual<typeof import('../../api/trackers')>('../../api/trackers')
  return {
    ...actual,
    trackersApi: {
      ...actual.trackersApi,
      get: (...args: unknown[]) => mockGet(...args),
      listSignals: (...args: unknown[]) => mockListSignals(...args),
      listAuditLog: (...args: unknown[]) => mockListAuditLog(...args),
    },
  }
})

vi.mock('../../contexts/auth', () => ({
  useAuth: () => ({ isAuthenticated: true, token: 'test-jwt', logout: vi.fn() }),
}))
vi.mock('../../contexts/WSContext', () => ({
  WSProvider: ({ children }: { children: ReactNode }) => children,
}))
vi.mock('../../components/ui/Layout', async () => {
  const { Outlet } = await import('react-router-dom')
  return { default: () => <Outlet /> }
})

function renderCase() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={['/cases/case-1']}>
        <App />
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

describe('A Case promoted from a Situation', () => {
  beforeEach(() => {
    mockGet.mockReset().mockResolvedValue(caseFixture)
    mockListSignals.mockReset().mockResolvedValue(signalsFixture)
    mockListAuditLog.mockReset()
  })

  it('is titled with the Situation name', async () => {
    renderCase()

    expect(await screen.findByRole('heading', { name: caseFixture.title })).toBeInTheDocument()
    expect(mockGet).toHaveBeenCalledWith('case-1')
  })

  it('counts its linked signals on the overview rather than showing a dash', async () => {
    renderCase()

    const stat = (await screen.findByText('Signals', { selector: 'p' })).parentElement!
    expect(stat).toHaveTextContent(String(signalsFixture.length))
  })

  it('lists every linked signal on the signals tab', async () => {
    renderCase()

    fireEvent.click(await screen.findByRole('tab', { name: /Signals/ }))

    expect(mockListSignals).toHaveBeenCalledWith('case-1')
    expect(await screen.findByText('A public call names 2026-07-20')).toBeInTheDocument()
    expect(screen.queryByText('No signals linked to this case.')).not.toBeInTheDocument()
    expect(screen.getAllByText(/^Detected /)).toHaveLength(signalsFixture.length)
    expect(screen.getAllByText('(multi_source_convergence)')).toHaveLength(
      signalsFixture.filter((s) => s.signal_type === 'multi_source_convergence').length,
    )
    expect(screen.getByText('(mobilization_call)')).toBeInTheDocument()
  })

  it('shows the signal count on the signals tab', async () => {
    renderCase()

    const tab = await screen.findByRole('tab', { name: /Signals/ })
    expect(within(tab).getByText(String(signalsFixture.length))).toBeInTheDocument()
  })

  it('records the promotion in its audit log by Situation name', async () => {
    mockListAuditLog.mockResolvedValue([
      {
        id: 'audit-1',
        tracker_id: 'case-1',
        action: 'promoted_from_situation',
        actor_id: 'user-1',
        detail: { situation_id: 'situation-1', situation_name: caseFixture.title },
        created_at: '2026-10-19T09:00:00Z',
      },
    ])
    renderCase()

    fireEvent.click(await screen.findByRole('tab', { name: 'Audit Log' }))

    expect(
      await screen.findByText(`Promoted from Situation "${caseFixture.title}"`),
    ).toBeInTheDocument()
  })
})
