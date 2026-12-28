import type { SituationWarning } from '../../api/situations'
import { formatDays, formatPublicationDay } from './format'

/**
 * Warning Time and Observed For - issue #64. See ADR 0008.
 *
 * Two different claims, always shown apart. Warning Time is the lead time a
 * reader of the open source had: from the first publication stating the
 * date to the date itself. Observed For is how long the Situation was
 * visible before that date: from its earliest signal. A Situation with no
 * call stating a future date renders nothing here, never a zero.
 */
export function SituationWarningPanel({ warning }: { warning: SituationWarning | null }) {
  if (!warning) return null
  return (
    <section
      aria-label="Warning Time"
      className="rounded-lg border border-anveshak-border bg-anveshak-card px-4 py-3"
    >
      <dl className="grid grid-cols-3 gap-4">
        <div>
          <dt className="text-[10px] font-semibold uppercase tracking-wide text-text-muted">
            Stated date
          </dt>
          <dd className="mt-0.5 text-sm font-semibold text-text-primary">
            {formatPublicationDay(warning.stated_date)}
          </dd>
          <dd className="text-[10px] text-text-muted">
            A date the content named. Not that anything happened.
          </dd>
        </div>
        <div>
          <dt className="text-[10px] font-semibold uppercase tracking-wide text-text-muted">
            Warning Time
          </dt>
          <dd className="mt-0.5 text-sm font-semibold text-text-primary">
            {formatDays(warning.warning_time_days)}
          </dd>
          <dd className="text-[10px] text-text-muted">
            First stated {formatPublicationDay(warning.first_stated_at)}
          </dd>
        </div>
        <div>
          <dt className="text-[10px] font-semibold uppercase tracking-wide text-text-muted">
            Observed For
          </dt>
          <dd className="mt-0.5 text-sm font-semibold text-text-primary">
            {warning.observed_for_days === null
              ? 'Not before the date'
              : formatDays(warning.observed_for_days)}
          </dd>
          <dd className="text-[10px] text-text-muted">From the earliest signal to the date</dd>
        </div>
      </dl>
    </section>
  )
}
