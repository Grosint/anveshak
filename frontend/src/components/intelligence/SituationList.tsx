import { useEffect, useRef, useState } from 'react'
import { useMutation, useQuery } from '@tanstack/react-query'
import { Link } from 'react-router-dom'
import {
  situationKeys,
  situationsApi,
  type SituationNarrative,
  type SituationSummary,
} from '../../api/situations'
import { Badge } from '../ui/Badge'
import { Button } from '../ui/Button'
import { Spinner } from '../ui/Spinner'
import { SituationPhaseBadge } from '../situations/SituationPhaseBadge'
import { UnacknowledgedSignals } from '../situations/UnacknowledgedSignals'
import { formatDays, formatPublicationDay } from '../situations/format'

/**
 * Situations in a Topic - issues #60, #62, #63, #64. See ADR 0008.
 *
 * Sits beside the narrative cards rather than replacing them, so there is a
 * fallback while binding proves out on real data. A Situation without a name
 * says so: borrowing a cluster label would show a name that changes every
 * clustering pass. The member narratives are listed under each Situation as
 * its drill-down detail, which is also what tells two unnamed ones apart.
 *
 * A name is chosen once by the analyst worker and only changes when the
 * membership turns over or an analyst asks. Former names stay visible, so
 * notes written under an older name can still be matched to the Situation.
 *
 * Each Situation's heading opens its own page, with the dated arc (#63).
 *
 * Each row carries the Situation's phase, how many of its signals nobody has
 * acknowledged, and its Warning Time where content stated a future date, so
 * an analyst can triage without opening every timeline (#64).
 */

/** How often the list is re-read while a requested name is being chosen. */
const RENAME_POLL_MS = 10_000
/** A naming job on a CPU host can take minutes; stop polling after this. */
const RENAME_POLL_LIMIT_MS = 5 * 60_000

/** named_at of each Situation when a new name was asked for. */
type RenameRequests = Record<string, string | null>

function omitKey<T>(record: Record<string, T>, key: string): Record<string, T> {
  const next = { ...record }
  delete next[key]
  return next
}

/** A request is waiting until named_at moves, which means the new name landed. */
function isAwaitingName(situation: SituationSummary, requested: RenameRequests): boolean {
  return situation.id in requested && situation.named_at === requested[situation.id]
}
interface SituationListProps {
  topicId: string
  onSelectNarrative?: (narrative: SituationNarrative) => void
}

export function SituationList({ topicId, onSelectNarrative }: SituationListProps) {
  const [requested, setRequested] = useState<RenameRequests>({})
  const [failed, setFailed] = useState<Record<string, true>>({})
  const timers = useRef<ReturnType<typeof setTimeout>[]>([])
  useEffect(() => () => timers.current.forEach(clearTimeout), [])

  const { data, isLoading, isError } = useQuery({
    queryKey: situationKeys.list(topicId),
    queryFn: () => situationsApi.list(topicId),
    enabled: !!topicId,
    staleTime: 60_000,
    refetchInterval: (query) =>
      (query.state.data ?? []).some((s) => isAwaitingName(s, requested)) ? RENAME_POLL_MS : false,
  })

  const situations = data ?? []

  const rename = useMutation({
    mutationFn: (situation: SituationSummary) => situationsApi.rename(topicId, situation.id),
    onMutate: (situation) => {
      setFailed((current) => omitKey(current, situation.id))
    },
    onSuccess: (_, situation) => {
      setRequested((current) => ({ ...current, [situation.id]: situation.named_at }))
      // If the job fails the name never moves. Stop waiting after longer than
      // a naming job takes, so the current name stands and the analyst can
      // ask again.
      timers.current.push(
        setTimeout(() => {
          setRequested((current) => omitKey(current, situation.id))
        }, RENAME_POLL_LIMIT_MS),
      )
    },
    onError: (_, situation) => {
      setFailed((current) => ({ ...current, [situation.id]: true }))
    },
  })

  return (
    <section aria-label="Situations">
      <h2 className="text-[11px] font-bold text-text-muted uppercase tracking-widest mb-3">
        Situations
      </h2>

      {isLoading ? (
        <div className="py-6"><Spinner label="Loading situations..." /></div>
      ) : isError ? (
        <p className="text-[11px] text-text-muted py-3">
          Could not load Situations. Try refreshing.
        </p>
      ) : situations.length === 0 ? (
        <p className="text-[11px] text-text-muted py-3">
          No Situations in this Topic yet. A Situation forms when narratives share an
          identifier such as a UPI ID, a phone number or a Telegram handle.
        </p>
      ) : (
        <ul className="space-y-2">
          {situations.map((situation) => (
            <li
              key={situation.id}
              aria-label={situation.name ?? 'Unnamed Situation'}
              className="rounded-lg border border-anveshak-border bg-anveshak-card p-3"
            >
              <div className="flex items-start justify-between gap-3">
                <div className="min-w-0 flex-1">
                  <h3
                    className={`text-sm font-semibold leading-snug ${
                      situation.name ? 'text-text-primary' : 'text-text-secondary italic'
                    }`}
                  >
                    <Link
                      to={`/topics/${topicId}/situations/${situation.id}`}
                      className="hover:text-anveshak-accent transition-colors"
                    >
                      {situation.name ?? 'Unnamed Situation'}
                    </Link>
                  </h3>
                  {!situation.name && (
                    <p className="text-[11px] text-text-muted mt-0.5">
                      Not named yet. A name is chosen once over the whole story.
                    </p>
                  )}
                  {situation.warning && (
                    <p className="text-[11px] text-text-secondary mt-1">
                      {formatDays(situation.warning.warning_time_days)} of warning before{' '}
                      {formatPublicationDay(situation.warning.stated_date)}
                    </p>
                  )}
                  {situation.former_names.length > 0 && (
                    <div className="mt-1 flex flex-wrap items-baseline gap-x-1.5 text-[11px] text-text-muted">
                      <span>Formerly</span>
                      <ul aria-label="Former names" className="flex flex-wrap gap-x-1.5">
                        {situation.former_names.map((former, i) => (
                          <li
                            key={`${former.named_at}-${i}`}
                            title={`Named ${formatDate(former.named_at)}, replaced ${formatDate(former.superseded_at)}`}
                            className="italic after:content-['·'] after:not-italic after:ml-1.5 last:after:content-none"
                          >
                            {former.name}
                          </li>
                        ))}
                      </ul>
                    </div>
                  )}
                  <ul className="mt-2 space-y-1" aria-label="Narratives in this Situation">
                    {situation.narratives.map((narrative) => (
                      <li key={narrative.id}>
                        <button
                          type="button"
                          onClick={() => onSelectNarrative?.(narrative)}
                          disabled={!onSelectNarrative}
                          className="text-left text-xs text-text-secondary hover:text-anveshak-accent disabled:hover:text-text-secondary transition-colors"
                        >
                          <span aria-hidden="true" className="text-text-muted mr-1.5">↳</span>
                          {narrative.label}
                        </button>
                      </li>
                    ))}
                  </ul>
                </div>
                <div className="flex flex-col items-end gap-1.5 shrink-0">
                  <div className="flex items-center gap-2">
                    <SituationPhaseBadge phase={situation.phase} />
                    <Badge variant="accent">
                      {situation.cluster_count}{' '}
                      {situation.cluster_count === 1 ? 'narrative' : 'narratives'}
                    </Badge>
                    <span className="text-[10px] text-text-muted">
                      {situation.independent_source_count} independent{' '}
                      {situation.independent_source_count === 1 ? 'source' : 'sources'}
                    </span>
                  </div>
                  <span className="text-[10px]">
                    <UnacknowledgedSignals count={situation.unacknowledged_signal_count} />
                  </span>
                  {isAwaitingName(situation, requested) ? (
                    <p
                      role="status"
                      title="The new name appears here once the worker has chosen it."
                      className="px-2.5 py-1.5 text-xs text-text-muted"
                    >
                      New name requested
                    </p>
                  ) : (
                    <Button
                      variant="ghost"
                      size="sm"
                      onClick={() => rename.mutate(situation)}
                      loading={rename.isPending && rename.variables?.id === situation.id}
                    >
                      {situation.name ? 'Rename' : 'Name now'}
                    </Button>
                  )}
                  {failed[situation.id] && (
                    <p role="alert" className="text-[10px] text-signal-high text-right">
                      Could not request a new name. Try again.
                    </p>
                  )}
                </div>
              </div>
            </li>
          ))}
        </ul>
      )}
    </section>
  )
}

function formatDate(iso: string): string {
  return new Date(iso).toLocaleDateString(undefined, {
    year: 'numeric',
    month: 'short',
    day: 'numeric',
  })
}
