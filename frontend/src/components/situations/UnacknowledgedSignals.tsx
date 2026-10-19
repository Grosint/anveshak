/**
 * Signals of a Situation nobody has acknowledged yet - issue #64.
 *
 * Read from the existing signal status, so the analyst sees what changed
 * since they last looked without anything tracking their reading. Reads
 * "7 new signals", or "No new signals" rather than nothing.
 */
export function UnacknowledgedSignals({ count }: { count: number }) {
  return (
    <span
      title="Signals still marked new, not yet acknowledged or dismissed."
      className={count > 0 ? 'text-signal-med' : 'text-text-muted'}
    >
      {count === 0 ? 'No new signals' : `${count} new ${count === 1 ? 'signal' : 'signals'}`}
    </span>
  )
}
