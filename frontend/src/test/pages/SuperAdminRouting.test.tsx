/**
 * A super-admin administers the platform and reads no intelligence - issue #82.
 *
 * The super-admin belongs to no organisation, and the API keeps every
 * organisation-scoped data route closed to it. The UI must not offer those
 * pages either, so every one of them sends the super-admin to platform
 * administration instead of rendering empty panels over a wall of 403s.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, useLocation } from 'react-router-dom'
import type { ReactNode } from 'react'
import App from '../../App'

const mockUseAuth = vi.hoisted(() => vi.fn())

vi.mock('../../contexts/auth', () => ({ useAuth: mockUseAuth }))
vi.mock('../../contexts/WSContext', () => ({
  WSProvider: ({ children }: { children: ReactNode }) => children,
}))
vi.mock('../../components/ui/Layout', async () => {
  const { Outlet } = await import('react-router-dom')
  return { default: () => <Outlet /> }
})

// Each page renders its own name and the path it was reached at, so a test
// can tell where a redirect landed without loading the real page.
function stubPage(name: string) {
  return {
    default: () => {
      const location = useLocation()
      return <p data-testid="page">{`${name} at ${location.pathname}`}</p>
    },
  }
}
vi.mock('../../pages/TopicsDashboard', () => stubPage('Topics'))
vi.mock('../../pages/TopicWorkspace', () => stubPage('TopicWorkspace'))
vi.mock('../../pages/SituationDetail', () => stubPage('SituationDetail'))
vi.mock('../../pages/ImageAnalysis', () => stubPage('Vision'))
vi.mock('../../pages/SignalsInbox', () => stubPage('Signals'))
vi.mock('../../pages/CandidateInbox', () => stubPage('Candidates'))
vi.mock('../../pages/Trackers', () => stubPage('Cases'))
vi.mock('../../pages/TrackerDetail', () => stubPage('CaseDetail'))
vi.mock('../../pages/Settings', () => stubPage('Settings'))

function signInAs(role: string) {
  mockUseAuth.mockReturnValue({
    isAuthenticated: true,
    token: 'test-jwt',
    logout: vi.fn(),
    user: { sub: 'u-1', role, exp: Date.now() / 1000 + 3600, iat: Date.now() / 1000 },
  })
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

const ORG_SCOPED_PATHS = [
  '/',
  '/topics',
  '/topics/t-1',
  '/topics/t-1/content',
  '/topics/t-1/map',
  '/topics/t-1/situations/s-1',
  '/signals',
  '/candidates',
  '/cases',
  '/cases/c-1',
  '/trackers/c-1',
  '/vision',
  '/reports',
  '/no-such-page',
]

describe('super-admin routing', () => {
  beforeEach(() => signInAs('super-admin'))

  it.each(ORG_SCOPED_PATHS)('sends the super-admin from %s to platform administration', (path) => {
    renderAt(path)
    expect(screen.getByTestId('page')).toHaveTextContent('Settings at /settings/organizations')
  })

  it.each(['/settings/organizations', '/settings/users'])(
    'lets the super-admin open %s',
    (path) => {
      renderAt(path)
      expect(screen.getByTestId('page')).toHaveTextContent(`Settings at ${path}`)
    },
  )
})

describe('organisation roles keep the intelligence pages', () => {
  it.each(['viewer', 'analyst', 'admin'])('lands the %s on Topics', (role) => {
    signInAs(role)
    renderAt('/')
    expect(screen.getByTestId('page')).toHaveTextContent('Topics at /topics')
  })

  it.each([
    ['/topics/t-1', 'TopicWorkspace'],
    ['/signals', 'Signals'],
    ['/cases/c-1', 'CaseDetail'],
  ])('lets an analyst open %s', (path, page) => {
    signInAs('analyst')
    renderAt(path)
    expect(screen.getByTestId('page')).toHaveTextContent(`${page} at ${path}`)
  })
})
