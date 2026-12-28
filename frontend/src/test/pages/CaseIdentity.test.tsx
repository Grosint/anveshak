/**
 * Cases name people, never show their ids - issue #81.
 *
 * The Assigned column on the Cases list showed a raw user id, and the Case
 * page did the same for the assignee, whoever concluded the Case, note
 * authors and audit actors. The API now sends each person's username beside
 * the id; an id with no user behind it reads as an unknown user.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import type { ReactNode } from 'react'
import App from '../../App'
import type { Tracker, TrackerAuditEntry, TrackerNote } from '../../api/trackers'

const ANALYST_ID = 'a0000000-0000-0000-0000-000000000001'
const ADMIN_ID = 'a0000000-0000-0000-0000-000000000002'
const DELETED_ID = 'a0000000-0000-0000-0000-00000000dead'
const UUID = /[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/

const mockList = vi.fn()
const mockGet = vi.fn()
const mockListNotes = vi.fn()
const mockListAuditLog = vi.fn()
vi.mock('../../api/trackers', async () => {
  const actual = await vi.importActual<typeof import('../../api/trackers')>('../../api/trackers')
  return {
    ...actual,
    trackersApi: {
      ...actual.trackersApi,
      list: (...args: unknown[]) => mockList(...args),
      get: (...args: unknown[]) => mockGet(...args),
      listNotes: (...args: unknown[]) => mockListNotes(...args),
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

function makeCase(overrides: Partial<Tracker> = {}): Tracker {
  return {
    id: 'case-1',
    case_number: 'TRK-2026-0028',
    topic_id: 'topic-1',
    topic_name: 'Youth Grievance',
    title: 'Edited recruitment-calendar image circulated as official order',
    status: 'concluded',
    priority: 'high',
    assigned_to: ANALYST_ID,
    assigned_to_name: 'demo@anveshak.local',
    created_by: ADMIN_ID,
    concluded_by: ADMIN_ID,
    concluded_by_name: 'admin@anveshak.local',
    concluded_at: '2026-08-28T15:30:00Z',
    closing_summary: 'Referred to the cyber cell under the existing FIR.',
    content_count: 2,
    pending_count: 0,
    created_at: '2026-07-22T08:00:00Z',
    updated_at: '2026-08-28T15:30:00Z',
    ...overrides,
  }
}

function renderAt(path: string) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}>
        <App />
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

describe('The Cases list', () => {
  beforeEach(() => {
    mockList.mockReset()
  })

  it('names the assignee rather than showing their id', async () => {
    mockList.mockResolvedValue({
      items: [makeCase(), makeCase({ id: 'case-2', case_number: 'TRK-2026-0039', assigned_to: undefined, assigned_to_name: null })],
      total: 2,
    })
    renderAt('/cases')

    expect(await screen.findByText('demo@anveshak.local')).toBeInTheDocument()
    expect(screen.getByRole('table')).not.toHaveTextContent(UUID)
  })

  it('reads an assignee with no user behind the id as unknown, never as the id', async () => {
    mockList.mockResolvedValue({
      items: [makeCase({ assigned_to: DELETED_ID, assigned_to_name: null })],
      total: 1,
    })
    renderAt('/cases')

    expect(await screen.findByText('Unknown user')).toBeInTheDocument()
    expect(screen.getByRole('table')).not.toHaveTextContent(UUID)
  })
})

describe('A Case page', () => {
  const notes: TrackerNote[] = [
    {
      id: 'note-1',
      tracker_id: 'case-1',
      user_id: ANALYST_ID,
      user_name: 'demo@anveshak.local',
      body: 'One UPI handle across four sources.',
      created_at: '2026-07-21T09:20:00Z',
    },
  ]
  const audit: TrackerAuditEntry[] = [
    {
      id: 'audit-1',
      tracker_id: 'case-1',
      action: 'assigned',
      actor_id: ADMIN_ID,
      actor_name: 'admin@anveshak.local',
      detail: { assigned_to: ANALYST_ID },
      assigned_to_name: 'demo@anveshak.local',
      created_at: '2026-07-22T08:01:00Z',
    },
    {
      id: 'audit-2',
      tracker_id: 'case-1',
      action: 'created',
      actor_id: DELETED_ID,
      actor_name: null,
      detail: { case_number: 'TRK-2026-0028' },
      assigned_to_name: null,
      created_at: '2026-07-22T08:00:00Z',
    },
  ]

  beforeEach(() => {
    mockGet.mockReset().mockResolvedValue(makeCase())
    mockListNotes.mockReset().mockResolvedValue(notes)
    mockListAuditLog.mockReset().mockResolvedValue(audit)
  })

  it('names the assignee and whoever concluded it', async () => {
    renderAt('/cases/case-1')

    await screen.findByRole('heading', { name: makeCase().title })
    expect(screen.getByText('demo@anveshak.local')).toBeInTheDocument()
    expect(screen.getByText(/by admin@anveshak\.local/)).toBeInTheDocument()
    expect(document.body).not.toHaveTextContent(UUID)
  })

  it('names the author of a note', async () => {
    renderAt('/cases/case-1')

    fireEvent.click(await screen.findByRole('tab', { name: 'Notes' }))
    expect(await screen.findByText(notes[0].body)).toBeInTheDocument()
    expect(screen.getAllByText('demo@anveshak.local').length).toBeGreaterThan(1)
    expect(document.body).not.toHaveTextContent(UUID)
  })

  it('names the actor and the assignee in the audit log', async () => {
    renderAt('/cases/case-1')

    fireEvent.click(await screen.findByRole('tab', { name: 'Audit Log' }))
    expect(await screen.findByText('admin@anveshak.local')).toBeInTheDocument()
    expect(screen.getByText('Assigned to demo@anveshak.local')).toBeInTheDocument()
    expect(screen.getByText('Unknown user')).toBeInTheDocument()
    expect(document.body).not.toHaveTextContent(UUID)
  })

  it('describes an added item in words rather than as JSON', async () => {
    mockListAuditLog.mockResolvedValue([
      {
        id: 'audit-3',
        tracker_id: 'case-1',
        action: 'content_added',
        actor_id: ANALYST_ID,
        actor_name: 'demo@anveshak.local',
        detail: { content_item_id: 'item-1', attached_by: 'manual' },
        assigned_to_name: null,
        created_at: '2026-07-17T13:07:00Z',
      },
    ])
    renderAt('/cases/case-1')

    fireEvent.click(await screen.findByRole('tab', { name: 'Audit Log' }))
    expect(await screen.findByText('Added an item')).toBeInTheDocument()
    expect(document.body).not.toHaveTextContent('content_item_id')
  })
})
