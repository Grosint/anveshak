import { describe, it, expect, vi } from 'vitest'
import { screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { Route, Routes, useLocation } from 'react-router-dom'
import Settings from '../../pages/Settings'
import { renderWithProviders } from '../test-utils'

// Mock the page components that Settings embeds
vi.mock('../../pages/SourceManager', () => ({
  default: (props: any) => (
    <div data-testid="source-manager" data-embedded={props.embedded}>
      SourceManager {props.embedded ? 'embedded' : 'standalone'}
    </div>
  ),
}))

vi.mock('../../pages/OrganizationManagement', () => ({
  default: () => <div data-testid="organization-management">OrganizationManagement</div>,
}))

vi.mock('../../pages/UserManagement', () => ({
  default: (props: any) => (
    <div data-testid="user-management" data-embedded={props.embedded}>
      UserManagement {props.embedded ? 'embedded' : 'standalone'}
    </div>
  ),
}))

const mockUseAuth = vi.hoisted(() => vi.fn())

function LocationProbe() {
  return <p data-testid="location">{useLocation().pathname}</p>
}

// Settings embeds the real AnalyticsDashboard, so stub the HTTP client and
// record every URL it asks for.
const mockApiGet = vi.hoisted(() => vi.fn())

vi.mock('../../api/client', () => ({
  default: { get: mockApiGet },
}))

const ANALYST_DASHBOARD = {
  content_volume_trend: [],
  content_by_platform: [],
  content_by_language: [],
  top_entities: [],
  sentiment_distribution: { positive: 0, neutral: 0, negative: 0, total: 0 },
  signal_activity_trend: [],
  recent_activity: [],
  active_topics: 4,
  kpis: {
    content_items_total: 4321,
    content_items_embedded: 4000,
    content_items_last_24h: 77,
    narrative_clusters_total: 9,
    signals_last_30d: 6,
    reports_last_30d: 2,
  },
}

// The routes the dashboard may call as an analyst. Anything else risks a 403:
// /system/pipeline-health is admin-only because its counts span every org.
const ANALYST_DASHBOARD_ROUTES = [
  '/api/v1/system/analytics-dashboard',
  '/api/v1/identifiers/convergence',
]

beforeEach(() => {
  mockApiGet.mockReset()
  mockApiGet.mockImplementation(async (url: string) => ({
    data: url === '/api/v1/system/analytics-dashboard' ? ANALYST_DASHBOARD : [],
  }))
})

vi.mock('../../contexts/AuthContext', () => ({
  AuthProvider: ({ children }: any) => children,
}))

vi.mock('../../contexts/auth', () => ({
  useAuth: mockUseAuth,
}))

function setMockRole(role: string) {
  mockUseAuth.mockReturnValue({
    isAuthenticated: true,
    login: vi.fn(),
    logout: vi.fn(),
    user: { sub: 'test-user', role, exp: Date.now() / 1000 + 3600, iat: Date.now() / 1000 },
    token: 'fake-token',
    secondsUntilExpiry: 3600,
  })
}

// Default to admin for existing tests
beforeEach(() => setMockRole('admin'))

function renderSettings(initialPath = '/settings/sources') {
  return renderWithProviders(
    <Routes>
      <Route path="/settings/:tab" element={<Settings />} />
      <Route path="/settings" element={<Settings />} />
    </Routes>,
    { routerProps: { initialEntries: [initialPath] } },
  )
}

describe('Settings page', () => {
  // ─────────────────────────────────────────────────────────────────────
  // Basic rendering
  // ─────────────────────────────────────────────────────────────────────

  it('renders Settings heading', async () => {
    renderSettings()
    expect(screen.getByText('Settings')).toBeInTheDocument()
  })

  it('has Sources and Users tabs', async () => {
    renderSettings()
    expect(screen.getByRole('tab', { name: /sources/i })).toBeInTheDocument()
    expect(screen.getByRole('tab', { name: /users/i })).toBeInTheDocument()
  })

  // ─────────────────────────────────────────────────────────────────────
  // Tab content
  // ─────────────────────────────────────────────────────────────────────

  it('shows SourceManager in embedded mode by default', async () => {
    renderSettings()
    const sm = screen.getByTestId('source-manager')
    expect(sm).toBeInTheDocument()
    expect(sm).toHaveTextContent('embedded')
  })

  it('shows UserManagement when Users tab is active', async () => {
    renderSettings('/settings/users')
    const um = screen.getByTestId('user-management')
    expect(um).toBeInTheDocument()
    expect(um).toHaveTextContent('embedded')
  })

  // ─────────────────────────────────────────────────────────────────────
  // Tab switching
  // ─────────────────────────────────────────────────────────────────────

  it('switches to Users tab on click', async () => {
    const user = userEvent.setup()
    renderSettings()

    expect(screen.getByTestId('source-manager')).toBeInTheDocument()

    await user.click(screen.getByRole('tab', { name: /users/i }))

    await waitFor(() => {
      expect(screen.getByTestId('user-management')).toBeInTheDocument()
      expect(screen.queryByTestId('source-manager')).not.toBeInTheDocument()
    })
  })

  // ─────────────────────────────────────────────────────────────────────
  // Active tab styling
  // ─────────────────────────────────────────────────────────────────────

  it('marks Sources tab as selected when on sources route', async () => {
    renderSettings()
    const sourcesTab = screen.getByRole('tab', { name: /sources/i })
    expect(sourcesTab).toHaveAttribute('aria-selected', 'true')
  })

  // ─────────────────────────────────────────────────────────────────────
  // Role-based tab visibility
  // ─────────────────────────────────────────────────────────────────────

  it('hides Users tab for analyst role', async () => {
    setMockRole('analyst')
    renderSettings()
    expect(screen.queryByRole('tab', { name: /users/i })).not.toBeInTheDocument()
  })

  it('shows Users tab for admin role', async () => {
    setMockRole('admin')
    renderSettings()
    expect(screen.getByRole('tab', { name: /users/i })).toBeInTheDocument()
  })

  it('hides Users tab for viewer role', async () => {
    setMockRole('viewer')
    renderSettings()
    expect(screen.queryByRole('tab', { name: /users/i })).not.toBeInTheDocument()
  })

  // ─────────────────────────────────────────────────────────────────────
  // Analyst on the dashboard (issue #75)
  // ─────────────────────────────────────────────────────────────────────

  it.each(['dashboard', 'users', 'organizations'])(
    'analyst on /settings/%s gets the dashboard and calls only routes analysts may use',
    async (tab) => {
      setMockRole('analyst')
      renderSettings(`/settings/${tab}`)

      expect(screen.getByRole('tab', { name: /dashboard/i })).toHaveAttribute('aria-selected', 'true')
      expect(await screen.findByText('4,321')).toBeInTheDocument()  // org-scoped Content Items
      expect(screen.getByText('Clusters').parentElement).toHaveTextContent('9')

      const urls = mockApiGet.mock.calls.map(([url]) => url)
      expect(urls).toContain('/api/v1/system/analytics-dashboard')
      for (const url of urls) {
        expect(ANALYST_DASHBOARD_ROUTES).toContain(url)
      }
    },
  )

  // ─────────────────────────────────────────────────────────────────────
  // Super-admin (issue #82)
  // ─────────────────────────────────────────────────────────────────────

  // The dashboard and the audit trail read one organisation's data, and the
  // super-admin belongs to none, so the API answers 403 on both.
  it('offers the super-admin only the platform administration tabs', () => {
    setMockRole('super-admin')
    renderSettings('/settings/organizations')
    const tabs = screen.getAllByRole('tab').map((t) => t.textContent)
    expect(tabs).toEqual(['Users', 'Organizations'])
  })

  it.each(['', '/dashboard', '/audit', '/sources', '/no-such-tab'])(
    'lands the super-admin on /settings%s at Organizations without calling a dashboard route',
    (suffix) => {
      setMockRole('super-admin')
      renderSettings(`/settings${suffix}`)
      expect(screen.getByRole('tab', { name: /organizations/i })).toHaveAttribute('aria-selected', 'true')
      expect(screen.getByTestId('organization-management')).toBeInTheDocument()
      expect(screen.queryByTestId('source-manager')).not.toBeInTheDocument()
      expect(mockApiGet).not.toHaveBeenCalled()
    },
  )

  it('rewrites a tab the role may not open to the tab it shows', async () => {
    setMockRole('super-admin')
    renderWithProviders(
      <Routes>
        <Route path="/settings/:tab" element={<><Settings /><LocationProbe /></>} />
      </Routes>,
      { routerProps: { initialEntries: ['/settings/dashboard'] } },
    )
    expect(await screen.findByTestId('location')).toHaveTextContent('/settings/organizations')
  })
})
