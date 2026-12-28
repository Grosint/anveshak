import { useQuery } from '@tanstack/react-query'
import { situationKeys, situationsApi } from '../../api/situations'
import { credibilityLabel } from '../../lib/domain'
import { externalHref } from '../../lib/url'
import { Badge } from '../ui/Badge'
import { Spinner } from '../ui/Spinner'
import { formatPublicationDay, formatPublicationWindow, spacedName } from './format'

/**
 * The evidence behind one timeline entry - issue #63.
 *
 * Every entry on a Situation's timeline is traceable to the content items
 * behind it, with the source that published each and that source's
 * credibility. An item with no Publication Time is listed, so nothing is
 * hidden, but it is marked and it never dates the entry.
 */

interface SituationEvidencePanelProps {
  topicId: string
  situationId: string
  signalId: string
}

export function SituationEvidencePanel({ topicId, situationId, signalId }: SituationEvidencePanelProps) {
  const { data, isLoading, isError } = useQuery({
    queryKey: situationKeys.evidence(topicId, situationId, signalId),
    queryFn: () => situationsApi.evidence(topicId, situationId, signalId),
    staleTime: 60_000,
  })

  return (
    <section aria-label="Evidence" className="rounded-lg border border-anveshak-border bg-anveshak-card p-3">
      {isLoading ? (
        <div className="py-6"><Spinner label="Loading evidence..." /></div>
      ) : isError || !data ? (
        <p className="text-[11px] text-text-muted py-3">Could not load the evidence. Try again.</p>
      ) : (
        <>
          <div className="flex items-center gap-2 flex-wrap">
            <h2 className="text-[11px] font-bold text-text-muted uppercase tracking-widest">Evidence</h2>
            <Badge variant="ghost">{spacedName(data.signal_type)}</Badge>
          </div>
          <p className="text-xs text-text-secondary mt-1.5">
            {data.earliest_published_at && data.published_at
              ? `Published ${formatPublicationWindow(data.earliest_published_at, data.published_at)}`
              : 'No item behind this entry has a publication time.'}
          </p>

          {data.items.length === 0 ? (
            <p className="text-[11px] text-text-muted py-3">No content items remain behind this entry.</p>
          ) : (
            <ul aria-label="Evidence items" className="mt-3 divide-y divide-anveshak-border">
              {data.items.map((item) => {
                const credibility = credibilityLabel(item.source_credibility)
                const href = externalHref(item.url)
                return (
                  <li key={item.id} className="py-2 first:pt-0 last:pb-0">
                    {href ? (
                      <a
                        href={href}
                        target="_blank"
                        rel="noopener noreferrer"
                        className="text-xs text-text-primary hover:text-anveshak-accent break-words"
                      >
                        {item.title || item.url}
                      </a>
                    ) : (
                      <span className="text-xs text-text-primary break-words">
                        {item.title || item.url || 'Untitled item'}
                      </span>
                    )}
                    <div className="flex items-center gap-2 flex-wrap mt-1 text-[10px] text-text-muted">
                      <span className="text-text-secondary">{item.source_name}</span>
                      <span>{item.platform}</span>
                      <span
                        className={`inline-flex items-center px-1.5 py-0.5 rounded font-medium ${credibility.color}`}
                        title="Source credibility now"
                      >
                        {credibility.label} credibility {Math.round(item.source_credibility)}
                      </span>
                      {item.published_at ? (
                        <time dateTime={item.published_at}>{formatPublicationDay(item.published_at)}</time>
                      ) : (
                        <span className="italic">No publication time</span>
                      )}
                    </div>
                  </li>
                )
              })}
            </ul>
          )}
        </>
      )}
    </section>
  )
}
