import { describe, it, expect, vi, beforeEach } from 'vitest'
import { fireEvent, screen } from '@testing-library/react'
import Layout from '../../components/ui/Layout'
import { renderWithProviders } from '../test-utils'
import { sourcesApi } from '../../api/sources'

vi.mock('../../contexts/AuthContext', () => ({
  AuthProvider: ({ children }: any) => children,
}))

const mockUseAuth = vi.hoisted(() => vi.fn())

vi.mock('../../contexts/auth', () => ({ useAuth: mockUseAuth }))

function signInAs(role: string) {
  mockUseAuth.mockReturnValue({
    isAuthenticated: true,
    login: vi.fn(),
    logout: vi.fn(),
    user: { sub: 'admin_kaur', role, exp: Date.now() / 1000 + 3600, iat: Date.now() / 1000 },
    token: 'fake-token',
    secondsUntilExpiry: 3600,
  })
}

beforeEach(() => signInAs('analyst'))

vi.mock('../../contexts/WSContext', () => ({
  WSProvider: ({ children }: any) => children,
}))

vi.mock('../../contexts/ws', () => ({
  useWS: () => ({ subscribe: () => () => {}, status: 'connected' }),
}))

vi.mock('../../contexts/ThemeContext', () => ({
  ThemeProvider: ({ children }: any) => children,
}))

vi.mock('../../contexts/theme', () => ({
  useTheme: () => ({ toggle: vi.fn(), isDark: true }),
}))

vi.mock('../../api/sources', () => ({
  sourcesApi: {
    list: vi.fn().mockResolvedValue([]),
  },
}))

// Both desktop sidebar and mobile bottom nav render links — jsdom sees both.
// Use getAllByRole and check length >= 1 for nav items.

describe('Layout sidebar navigation', () => {
  // ─────────────────────────────────────────────────────────────────────
  // Primary nav items (4) — each rendered twice (desktop + mobile)
  // ─────────────────────────────────────────────────────────────────────

  it('has Topics nav link', () => {
    renderWithProviders(<Layout />)
    expect(screen.getAllByRole('link', { name: /topics/i }).length).toBeGreaterThanOrEqual(1)
  })

  it('has Signals nav link', () => {
    renderWithProviders(<Layout />)
    expect(screen.getAllByRole('link', { name: /signals/i }).length).toBeGreaterThanOrEqual(1)
  })

  it('has Vision nav link', () => {
    renderWithProviders(<Layout />)
    expect(screen.getAllByRole('link', { name: /vision/i }).length).toBeGreaterThanOrEqual(1)
  })

  it('has Cases nav link', () => {
    renderWithProviders(<Layout />)
    expect(screen.getAllByRole('link', { name: /cases/i }).length).toBeGreaterThanOrEqual(1)
  })

  // ─────────────────────────────────────────────────────────────────────
  // Settings nav item (after separator)
  // ─────────────────────────────────────────────────────────────────────

  it('has Settings nav link', () => {
    renderWithProviders(<Layout />)
    expect(screen.getAllByRole('link', { name: /settings/i }).length).toBeGreaterThanOrEqual(1)
  })

  // ─────────────────────────────────────────────────────────────────────
  // Removed nav items — should NOT exist
  // ─────────────────────────────────────────────────────────────────────

  it('does NOT have Trackers as a standalone nav link', () => {
    renderWithProviders(<Layout />)
    const links = screen.getAllByRole('link')
    const trackerLinks = links.filter((l) => l.textContent?.trim() === 'Trackers')
    expect(trackerLinks).toHaveLength(0)
  })

  it('does NOT have Reports as a standalone nav link', () => {
    renderWithProviders(<Layout />)
    const links = screen.getAllByRole('link')
    const reportLinks = links.filter((l) => l.textContent?.trim() === 'Reports')
    expect(reportLinks).toHaveLength(0)
  })

  it('does NOT have Sources as a standalone nav link', () => {
    renderWithProviders(<Layout />)
    const links = screen.getAllByRole('link')
    const sourcesLinks = links.filter((l) => l.textContent?.trim() === 'Sources')
    expect(sourcesLinks).toHaveLength(0)
  })

  it('does NOT have Users as a standalone nav link', () => {
    renderWithProviders(<Layout />)
    const links = screen.getAllByRole('link')
    const usersLinks = links.filter((l) => l.textContent?.trim() === 'Users')
    expect(usersLinks).toHaveLength(0)
  })

  it('does NOT have Schedules as a standalone nav link', () => {
    renderWithProviders(<Layout />)
    const links = screen.getAllByRole('link')
    const schedLinks = links.filter((l) => l.textContent?.trim() === 'Schedules')
    expect(schedLinks).toHaveLength(0)
  })

  it('does NOT have Identifiers as a standalone nav link', () => {
    renderWithProviders(<Layout />)
    const links = screen.getAllByRole('link')
    const idLinks = links.filter((l) => l.textContent?.trim() === 'Identifiers')
    expect(idLinks).toHaveLength(0)
  })

  it('opens the identifier search on Cmd+K', () => {
    renderWithProviders(<Layout />)
    fireEvent.keyDown(document, { key: 'k', metaKey: true })
    expect(screen.getByRole('heading', { name: 'Search Identifiers' })).toBeInTheDocument()
  })

  it('shows the signal connection indicator', () => {
    renderWithProviders(<Layout />)
    expect(screen.getByLabelText('WebSocket connected')).toBeInTheDocument()
  })

  it('shows no platform administration note', () => {
    renderWithProviders(<Layout />)
    expect(screen.queryByText(/platform administration/i)).not.toBeInTheDocument()
  })

  it('has a global identifier search button', () => {
    renderWithProviders(<Layout />)
    expect(screen.getByRole('button', { name: /search identifiers/i })).toBeInTheDocument()
  })

  // ─────────────────────────────────────────────────────────────────────
  // User footer
  // ─────────────────────────────────────────────────────────────────────

  it('shows user initials circle', () => {
    renderWithProviders(<Layout />)
    // "admin_kaur" → "AK"
    expect(screen.getByText('AK')).toBeInTheDocument()
  })

  it('shows username in footer', () => {
    renderWithProviders(<Layout />)
    expect(screen.getByText('admin_kaur')).toBeInTheDocument()
  })

  it('has a sign out button', () => {
    renderWithProviders(<Layout />)
    expect(screen.getByRole('button', { name: /sign out/i })).toBeInTheDocument()
  })

  it('shows user role in sidebar instead of "Signed in"', () => {
    renderWithProviders(<Layout />)
    expect(screen.getByText('Analyst')).toBeInTheDocument()
    expect(screen.queryByText('Signed in')).not.toBeInTheDocument()
  })
})

// The super-admin belongs to no organisation and the API answers 403 on every
// organisation-scoped page, so the sidebar offers platform administration only.
// Issue #82.
describe('Layout for the super-admin', () => {
  beforeEach(() => signInAs('super-admin'))

  it.each(['Topics', 'Signals', 'Candidates', 'Cases', 'Vision'])('hides the %s nav link', (label) => {
    renderWithProviders(<Layout />)
    const links = screen.queryAllByRole('link').filter((l) => l.textContent?.trim() === label)
    expect(links).toHaveLength(0)
  })

  it('does not poll sources, which belong to organisations', () => {
    vi.mocked(sourcesApi.list).mockClear()
    renderWithProviders(<Layout />)
    expect(sourcesApi.list).not.toHaveBeenCalled()
  })

  it('keeps the Settings nav link', () => {
    renderWithProviders(<Layout />)
    expect(screen.getAllByRole('link', { name: /settings/i }).length).toBeGreaterThanOrEqual(1)
  })

  it('hides the identifier search, which reads organisation data', () => {
    renderWithProviders(<Layout />)
    expect(screen.queryByRole('button', { name: /search identifiers/i })).not.toBeInTheDocument()
    fireEvent.keyDown(document, { key: 'k', metaKey: true })
    expect(screen.queryByRole('heading', { name: 'Search Identifiers' })).not.toBeInTheDocument()
  })

  it('says why the intelligence pages are missing', () => {
    renderWithProviders(<Layout />)
    expect(screen.getByText(/topics, signals and cases belong to an organisation/i)).toBeInTheDocument()
  })

  it('shows no signal connection indicator, since it receives no signals', () => {
    renderWithProviders(<Layout />)
    expect(screen.queryByLabelText(/websocket/i)).not.toBeInTheDocument()
  })

  it('names the role in the footer', () => {
    renderWithProviders(<Layout />)
    expect(screen.getByText('Super-admin')).toBeInTheDocument()
  })
})
