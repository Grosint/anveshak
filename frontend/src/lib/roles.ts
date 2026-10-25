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

/**
 * Why the signed-in user may not edit or delete a user, or null when they may.
 * The API refuses the same two cases (issue #85): nobody changes their own
 * account from the Users tab, and no super-admin account is changed or deleted.
 */
export function userLockReason(
  target: { id: string; role: string },
  signedInId: string | undefined,
): string | null {
  if (target.id === signedInId) return 'You cannot change or delete your own account'
  if (isPlatformAdmin(target.role)) return 'A super-admin account cannot be changed or deleted'
  return null
}

/** Where a role lands after sign-in, and where a page it may not open sends it. */
export function homePath(role: string | undefined): string {
  return isPlatformAdmin(role) ? '/settings/organizations' : '/topics'
}
