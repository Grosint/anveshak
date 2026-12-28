import { Navigate, useParams, useNavigate } from 'react-router-dom'
import { useAuth } from '../contexts/auth'
import { isPlatformAdmin } from '../lib/roles'
import SourceManager from './SourceManager'
import UserManagement from './UserManagement'
import OrganizationManagement from './OrganizationManagement'
import AuditTrailPage from '../components/audit/AuditTrailPage'
import AnalyticsDashboard from './AnalyticsDashboard'

type SettingsTab = 'sources' | 'users' | 'organizations' | 'audit' | 'dashboard'

// An org-scoped tab reads or changes one organisation's data. Sources count:
// an organisation sees a source through `org_sources`, and the API keeps
// every source change to analysts and admins. The super-admin belongs to no
// organisation and the API answers 403 there, so it never sees one. Issue #82.
const ALL_TABS: {
  key: SettingsTab
  label: string
  adminOnly?: boolean
  superAdminOnly?: boolean
  orgScoped?: boolean
}[] = [
  { key: 'dashboard',     label: 'Dashboard', orgScoped: true },
  { key: 'sources',       label: 'Sources', orgScoped: true },
  { key: 'users',         label: 'Users', adminOnly: true },
  { key: 'organizations', label: 'Organizations', superAdminOnly: true },
  { key: 'audit',         label: 'Audit Trail', orgScoped: true },
]

export default function Settings() {
  const { tab } = useParams<{ tab: string }>()
  const navigate = useNavigate()
  const { user } = useAuth()
  const platformAdmin = isPlatformAdmin(user?.role)
  const isAdmin = user?.role === 'admin' || platformAdmin
  const tabs = ALL_TABS.filter((t) => {
    if (t.orgScoped && platformAdmin) return false
    if (t.superAdminOnly) return platformAdmin
    if (t.adminOnly) return isAdmin
    return true
  })
  // A tab the role may not open falls back to the role's first page.
  const fallbackTab: SettingsTab = platformAdmin ? 'organizations' : 'dashboard'
  const activeTab: SettingsTab = tabs.find((t) => t.key === tab)?.key ?? fallbackTab
  // Keep the address on the tab shown, so a reload or a shared link opens it.
  if (tab !== activeTab) return <Navigate to={`/settings/${activeTab}`} replace />

  return (
    <div className="h-full flex flex-col">
      {/* Header */}
      <div className="px-6 pt-6 pb-0 border-b border-anveshak-border">
        <h1 className="text-xl font-semibold text-text-primary">Settings</h1>
        <p className="text-sm text-text-muted mt-0.5 mb-3">Platform configuration and administration</p>

        {/* Tabs */}
        <div className="flex" role="tablist">
          {tabs.map((t) => (
            <button
              key={t.key}
              role="tab"
              aria-selected={activeTab === t.key}
              onClick={() => navigate(`/settings/${t.key}`, { replace: true })}
              className={`px-4 py-2.5 text-sm font-medium transition-colors focus-visible:outline-none ${
                activeTab === t.key
                  ? 'text-anveshak-accent border-b-2 border-anveshak-accent'
                  : 'text-text-muted hover:text-text-primary'
              }`}
            >
              {t.label}
            </button>
          ))}
        </div>
      </div>

      {/* Tab content */}
      <div className="flex-1 overflow-hidden">
        {activeTab === 'dashboard' && <AnalyticsDashboard embedded />}
        {activeTab === 'sources' && <SourceManager embedded />}
        {activeTab === 'users' && <UserManagement embedded />}
        {activeTab === 'organizations' && <OrganizationManagement embedded />}
        {activeTab === 'audit' && <AuditTrailPage embedded />}
      </div>
    </div>
  )
}
