import { useQuery } from '@tanstack/react-query'
import { situationKeys, situationsApi, type SituationNarrative } from '../../api/situations'
import { Badge } from '../ui/Badge'
import { Spinner } from '../ui/Spinner'

/**
 * Situations in a Topic - issue #60. See ADR 0008.
 *
 * Sits beside the narrative cards rather than replacing them, so there is a
 * fallback while binding proves out on real data. A Situation without a name
 * says so: borrowing a cluster label would show a name that changes every
 * clustering pass. The member narratives are listed under each Situation as
 * its drill-down detail, which is also what tells two unnamed ones apart.
 */
interface SituationListProps {
  topicId: string
  onSelectNarrative?: (narrative: SituationNarrative) => void
}

export function SituationList({ topicId, onSelectNarrative }: SituationListProps) {
  const { data, isLoading, isError } = useQuery({
    queryKey: situationKeys.list(topicId),
    queryFn: () => situationsApi.list(topicId),
    enabled: !!topicId,
    staleTime: 60_000,
  })

  const situations = data ?? []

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
              className="rounded-lg border border-anveshak-border bg-anveshak-card p-3"
            >
              <div className="flex items-start justify-between gap-3">
                <div className="min-w-0 flex-1">
                  {situation.name ? (
                    <h3 className="text-sm font-semibold text-text-primary leading-snug">
                      {situation.name}
                    </h3>
                  ) : (
                    <>
                      <h3 className="text-sm font-semibold text-text-secondary italic leading-snug">
                        Unnamed Situation
                      </h3>
                      <p className="text-[11px] text-text-muted mt-0.5">
                        Not named yet. A name is chosen once over the whole story.
                      </p>
                    </>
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
                <div className="flex items-center gap-2 shrink-0">
                  <Badge variant="accent">
                    {situation.cluster_count}{' '}
                    {situation.cluster_count === 1 ? 'narrative' : 'narratives'}
                  </Badge>
                  <span className="text-[10px] text-text-muted">
                    {situation.independent_source_count} independent{' '}
                    {situation.independent_source_count === 1 ? 'source' : 'sources'}
                  </span>
                </div>
              </div>
            </li>
          ))}
        </ul>
      )}
    </section>
  )
}
