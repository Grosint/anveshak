/**
 * Integration tests for source manager seams:
 *
 * Warning counts ride on the source list; see source-manager-requests.test.tsx.
 * Seam 9: Source delete 409 → regex parse of content count (R9)
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, waitFor, fireEvent } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import SourceManager from '../../pages/SourceManager'
import { makeSource } from '../factories'

// ── Mocks ───────────────────────────────────────────────────────────────

const mockSourcesList = vi.fn()
const mockDelete = vi.fn()

vi.mock('../../api/sources', () => ({
  sourcesApi: {
    list: (...args: any[]) => mockSourcesList(...args),
    create: vi.fn().mockResolvedValue({ id: 'new', name: 'New' }),
    updateCredibility: vi.fn(),
    getAuditLog: vi.fn().mockResolvedValue([]),
    toggleActive: vi.fn(),
    checkHealth: vi.fn(),
    update: vi.fn(),
    delete: (...args: any[]) => mockDelete(...args),
  },
}))

vi.mock('../../contexts/auth', () => ({
  useAuth: () => ({
    isAuthenticated: true,
    token: 'test-jwt',
    user: { sub: 'analyst-1', exp: Math.floor(Date.now() / 1000) + 3600, iat: Math.floor(Date.now() / 1000) },
    login: vi.fn(),
    logout: vi.fn(),
    secondsUntilExpiry: 3600,
  }),
}))

function renderSourceManager() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  })
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter>
        <SourceManager />
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

beforeEach(() => {
  mockSourcesList.mockReset()
  mockDelete.mockReset()
})

// ── Seam 9: Delete 409 → regex content count (R9) ─────────────────────

describe('Seam 9: Delete 409 error parsing (R9)', () => {
  it('extracts content count from 409 error message', async () => {
    const source = makeSource({ id: 'src-del', name: 'Deletable Source' })
    mockSourcesList.mockResolvedValue({ items: [source], total: 1, offset: 0, limit: 50 })

    // First delete attempt returns 409 with content count
    mockDelete.mockRejectedValueOnce({
      response: { status: 409, data: { detail: 'Source has 42 content items linked' } },
    })

    renderSourceManager()

    // Wait for source to appear, then click to select it
    await waitFor(() => {
      expect(screen.getByText('Deletable Source')).toBeInTheDocument()
    })

    // Select the source to show detail panel
    fireEvent.click(screen.getByText('Deletable Source'))

    // Wait for detail panel, then click delete
    await waitFor(() => {
      expect(screen.getByRole('button', { name: /delete source/i })).toBeInTheDocument()
    })

    fireEvent.click(screen.getByRole('button', { name: /delete source/i }))

    // Click confirm
    await waitFor(() => {
      expect(screen.getByText(/confirm delete|delete anyway/i)).toBeInTheDocument()
    })

    fireEvent.click(screen.getByText(/confirm delete|delete anyway/i))

    // After 409, the content count should be extracted and displayed
    await waitFor(() => {
      expect(screen.getByText(/42 content item/)).toBeInTheDocument()
    })
  })
})

// ── Discovered sources (ADR 0014) ─────────────────────────────────────

describe('A discovered source is not flagged as unlinked', () => {
  it('shows Discovered, not the No topics warning, for an account search found', async () => {
    const source = makeSource({
      id: 'src-x',
      name: '@border_watch (Border Watch)',
      platform: 'twitter',
      url_or_handle: 'https://x.com/i/user/42',
      topic_links_count: 0,
      discovered: true,
    })
    mockSourcesList.mockResolvedValue({ items: [source], total: 1, offset: 0, limit: 50 })
    renderSourceManager()

    await waitFor(() => {
      expect(screen.getByText('@border_watch (Border Watch)')).toBeInTheDocument()
    })
    expect(screen.getByText('Discovered')).toBeInTheDocument()
    expect(screen.queryByText('No topics')).not.toBeInTheDocument()

    fireEvent.click(screen.getByText('@border_watch (Border Watch)'))
    await waitFor(() => {
      expect(screen.getByRole('button', { name: /delete source/i })).toBeInTheDocument()
    })
    expect(screen.queryByText('Not linked to any topic')).not.toBeInTheDocument()
  })

  it('still warns about an unlinked source an analyst registered', async () => {
    const source = makeSource({ id: 'src-rss', name: 'Lonely Feed', topic_links_count: 0 })
    mockSourcesList.mockResolvedValue({ items: [source], total: 1, offset: 0, limit: 50 })
    renderSourceManager()

    await waitFor(() => {
      expect(screen.getByText('No topics')).toBeInTheDocument()
    })
    expect(screen.queryByText('Discovered')).not.toBeInTheDocument()
  })
})

// ── Source health re-check ────────────────────────────────────────────

describe('Health re-check', () => {
  it('offers a re-check for a feed the API can probe', async () => {
    const source = makeSource({ id: 'src-feed', name: 'Probe Feed', platform: 'rss' })
    mockSourcesList.mockResolvedValue({ items: [source], total: 1, offset: 0, limit: 50 })
    renderSourceManager()

    await waitFor(() => expect(screen.getByText('Probe Feed')).toBeInTheDocument())
    fireEvent.click(screen.getByText('Probe Feed'))

    await waitFor(() => {
      expect(screen.getByRole('button', { name: 'Re-check Probe Feed' })).toBeInTheDocument()
    })
  })

  it('says a social source is checked by collection instead of offering a re-check', async () => {
    const source = makeSource({ id: 'src-tg', name: 'Channel One', platform: 'telegram' })
    mockSourcesList.mockResolvedValue({ items: [source], total: 1, offset: 0, limit: 50 })
    renderSourceManager()

    await waitFor(() => expect(screen.getByText('Channel One')).toBeInTheDocument())
    fireEvent.click(screen.getByText('Channel One'))

    await waitFor(() => {
      expect(screen.getByText('Updated each time this source is collected')).toBeInTheDocument()
    })
    expect(screen.queryByRole('button', { name: 'Re-check Channel One' })).not.toBeInTheDocument()
  })
})
