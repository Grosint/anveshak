/**
 * What each role may open in the UI.
 *
 * The super-admin administers the platform. It belongs to no organisation, so
 * the API keeps every organisation-scoped route closed to it: topics, signals,
 * candidates, cases, vision, the analytics dashboard and the audit trail.
 * The UI follows the same line rather than linking to pages that answer 403.
 * Issue #82 records the decision.
 */

const SUPER_ADMIN = 'super-admin'

/** True for the platform administration role, which belongs to no organisation. */
export function isPlatformAdmin(role: string | undefined): boolean {
  return role === SUPER_ADMIN
}

/** Where a role lands after sign-in, and where a page it may not open sends it. */
export function homePath(role: string | undefined): string {
  return isPlatformAdmin(role) ? '/settings/organizations' : '/topics'
}
