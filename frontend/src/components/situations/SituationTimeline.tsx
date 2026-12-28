import type { SituationTimelineEntry } from '../../api/situations'
import { Badge } from '../ui/Badge'
import { formatPublicationDay, formatPublicationWindow, spacedName } from './format'

/**
 * A Situation's timeline on Publication Time - issue #63. See ADR 0008.
 *
 * Each entry sits at the latest Publication Time among its evidence, never
 * at the time detection fired it, and names the signal type that produced
 * it. Entries are plotted oldest first. Evidence that cannot be dated is
 * kept off the line and reported underneath, so the analyst knows it exists.
 */

interface SituationTimelineProps {
  entries: SituationTimelineEntry[]
  undatedItemCount: number
  undatedSignalCount: number
  selectedSignalId: string | null
  onSelect: (entry: SituationTimelineEntry) => void
}

export function SituationTimeline({
  entries,
  undatedItemCount,
  undatedSignalCount,
  selectedSignalId,
  onSelect,
}: SituationTimelineProps) {
  const ordered = [...entries].sort((a, b) => a.published_at.localeCompare(b.published_at))

  return (
    <section aria-label="Timeline">
      <h2 className="text-[11px] font-bold text-text-muted uppercase tracking-widest mb-3">
        Timeline
      </h2>

      {ordered.length === 0 ? (
        <p className="text-[11px] text-text-muted py-3">
          No signal in this Situation has dated evidence yet.
        </p>
      ) : (
        <ol aria-label="Timeline entries" className="relative border-l border-anveshak-border ml-1.5">
          {ordered.map((entry) => {
            const selected = entry.signal_id === selectedSignalId
            return (
              <li key={entry.signal_id} className="pl-4 pb-2 last:pb-0 relative">
                <span
                  aria-hidden="true"
                  className={`absolute -left-[5px] top-3 h-2.5 w-2.5 rounded-full border ${
                    selected
                      ? 'bg-anveshak-accent border-anveshak-accent'
                      : 'bg-anveshak-card border-anveshak-border'
                  }`}
                />
                <button
                  type="button"
                  onClick={() => onSelect(entry)}
                  aria-pressed={selected}
                  className={`w-full text-left rounded-lg border p-2.5 transition-colors ${
                    selected
                      ? 'border-anveshak-accent bg-anveshak-accent/10'
                      : 'border-anveshak-border bg-anveshak-card hover:border-anveshak-accent/60'
                  }`}
                >
                  <div className="flex items-center gap-2 flex-wrap">
                    <time
                      dateTime={entry.published_at}
                      className="text-xs font-semibold text-text-primary tabular-nums"
                    >
                      {formatPublicationDay(entry.published_at)}
                    </time>
                    <Badge variant="ghost">{spacedName(entry.signal_type)}</Badge>
                  </div>
                  <p className="text-xs text-text-secondary mt-1 leading-snug">{entry.description}</p>
                  <p className="text-[10px] text-text-muted mt-1">
                    {entry.evidence_item_count}{' '}
                    {entry.evidence_item_count === 1 ? 'item' : 'items'} published{' '}
                    {formatPublicationWindow(entry.earliest_published_at, entry.published_at)}
                  </p>
                </button>
              </li>
            )
          })}
        </ol>
      )}

      {(undatedItemCount > 0 || undatedSignalCount > 0) && (
        <p role="note" className="text-[10px] text-text-muted mt-3">
          {undatedItemCount > 0 && (
            <>
              {undatedItemCount} {undatedItemCount === 1 ? 'item has' : 'items have'} no
              publication time and {undatedItemCount === 1 ? 'is' : 'are'} not on the timeline.
            </>
          )}
          {undatedItemCount > 0 && undatedSignalCount > 0 && ' '}
          {undatedSignalCount > 0 && (
            <>
              {undatedSignalCount} {undatedSignalCount === 1 ? 'signal has' : 'signals have'} no
              dated evidence and {undatedSignalCount === 1 ? 'is' : 'are'} not on the timeline.
            </>
          )}
        </p>
      )}
    </section>
  )
}
