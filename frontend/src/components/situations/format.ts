/**
 * Dates on a Situation's page - issue #63.
 *
 * Every date here is a Publication Time, and the server places a timeline
 * entry on a UTC day. Formatting in UTC keeps the day an analyst reads the
 * same day the API, a report and a colleague in another timezone read.
 */
export function formatPublicationDay(iso: string): string {
  return new Date(iso).toLocaleDateString('en-IN', {
    day: '2-digit',
    month: 'short',
    year: 'numeric',
    timeZone: 'UTC',
  })
}

/** "19 May 2026", or "19 May 2026 to 26 May 2026" for a window spanning days. */
export function formatPublicationWindow(earliest: string, latest: string): string {
  const from = formatPublicationDay(earliest)
  const to = formatPublicationDay(latest)
  return from === to ? from : `${from} to ${to}`
}

/** A stored type name such as `mobilization_call` or `PHONE_IN`, as an analyst reads it. */
export function spacedName(typeName: string): string {
  return typeName.replace(/_/g, ' ')
}

/** "1 day" or "10 days": a Warning Time or an Observed For, in whole UTC days. */
export function formatDays(days: number): string {
  return `${days} ${days === 1 ? 'day' : 'days'}`
}
