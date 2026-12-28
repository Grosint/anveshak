import { useState } from 'react'
import { Link, useParams } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { apiErrorStatus } from '../lib/apiError'
import { situationKeys, situationsApi, type SituationIdentifier } from '../api/situations'
import { useProvenance } from '../contexts/provenance'
import { ProvenancePanel } from '../components/provenance/ProvenancePanel'
import { SituationTimeline } from '../components/situations/SituationTimeline'
import { SituationEvidencePanel } from '../components/situations/SituationEvidencePanel'
import { SituationPhaseBadge } from '../components/situations/SituationPhaseBadge'
import { UnacknowledgedSignals } from '../components/situations/UnacknowledgedSignals'
import { SituationWarningPanel } from '../components/situations/SituationWarningPanel'
import { PromoteToCase } from '../components/situations/PromoteToCase'
import { spacedName } from '../components/situations/format'
import { Badge } from '../components/ui/Badge'
import { Spinner } from '../components/ui/Spinner'

/**
 * A Situation's own page - issues #63, #64, #65. See ADR 0008.
 *
 * The arc of one developing story as a single dated line: every date is a
 * Publication Time, every entry names the signal type behind it and opens
 * the content items, sources and credibility it rests on. The identifiers
 * that bound the Situation's narratives are shown together, so the analyst
 * can judge the join before relying on it, and take them into an FIR as one
 * connected set.
 *
 * The header carries the phase and how many signals are unacknowledged, and
 * Warning Time sits apart from Observed For, with no field at all for a
 * Situation whose content stated no future date (#64).
 *
 * Promoting the Situation to a Case is the one write on this page (#65).
 */
export default function SituationDetail() {
  const { topicId = '', situationId = '' } = useParams<{ topicId: string; situationId: string }>()
  const provenance = useProvenance()
  const [selectedSignalId, setSelectedSignalId] = useState<string | null>(null)

  const { data: situation, isLoading, error } = useQuery({
    queryKey: situationKeys.detail(topicId, situationId),
    queryFn: () => situationsApi.detail(topicId, situationId),
    enabled: !!topicId && !!situationId,
    staleTime: 60_000,
  })

  const backLink = (
    <Link
      to={`/topics/${topicId}`}
      className="text-xs text-text-muted hover:text-anveshak-accent mb-3 inline-flex items-center gap-1"
    >
      ← Topic workspace
    </Link>
  )

  if (isLoading) {
    return (
      <div className="flex items-center justify-center h-64">
        <Spinner size="lg" label="Loading situation..." />
      </div>
    )
  }

  if (!situation) {
    return (
      <div className="p-6">
        {backLink}
        <p className="text-text-muted text-sm">
          {apiErrorStatus(error) === 404
            ? 'This Situation was not found. It may have been archived, or belong to another Topic.'
            : 'Could not load this Situation. Try refreshing.'}
        </p>
      </div>
    )
  }

  const openIdentifier = (identifier: SituationIdentifier) =>
    provenance.push({
      entityType: 'identifier',
      entityId: identifier.entity_text,
      topicId,
      label: identifier.entity_text,
    })

  return (
    <div className="h-full flex flex-col">
      <div className="px-6 pt-5 pb-4 border-b border-anveshak-border shrink-0">
        {backLink}
        <div className="flex items-start justify-between gap-4">
          <div className="min-w-0">
            {situation.name ? (
              <h1 className="text-lg font-semibold text-text-primary">{situation.name}</h1>
            ) : (
              <>
                <h1 className="text-lg font-semibold text-text-secondary italic">Unnamed Situation</h1>
                <p className="text-[11px] text-text-muted mt-0.5">
                  Not named yet. A name is chosen once over the whole story.
                </p>
              </>
            )}
            {situation.former_names.length > 0 && (
              <p className="text-[11px] text-text-muted mt-1">
                Formerly {situation.former_names.map((f) => f.name).join(' · ')}
              </p>
            )}
          </div>
          <PromoteToCase topicId={topicId} situationId={situationId} named={!!situation.name} />
        </div>
        <div className="flex items-center gap-2 mt-2 flex-wrap">
          <SituationPhaseBadge phase={situation.phase} />
          <Badge variant="accent">
            {situation.cluster_count} {situation.cluster_count === 1 ? 'narrative' : 'narratives'}
          </Badge>
          <span className="text-xs text-text-muted">
            {situation.independent_source_count} independent{' '}
            {situation.independent_source_count === 1 ? 'source' : 'sources'}
          </span>
          <span aria-hidden="true" className="text-xs text-text-muted">·</span>
          <span className="text-xs">
            <UnacknowledgedSignals count={situation.unacknowledged_signal_count} />
          </span>
        </div>
      </div>

      <div className="flex-1 overflow-y-auto px-6 py-5 space-y-6">
        <SituationWarningPanel warning={situation.warning} />
        <section aria-label="Binding identifiers">
          <h2 className="text-[11px] font-bold text-text-muted uppercase tracking-widest mb-1">
            Binding identifiers
          </h2>
          <p className="text-[11px] text-text-muted mb-2">
            Identifiers shared by two or more of this Situation's narratives.
          </p>
          {situation.binding_identifiers === null ? (
            <p role="alert" className="text-[11px] text-text-muted">
              Identifier detail is unavailable right now. The timeline below is unaffected.
            </p>
          ) : situation.binding_identifiers.length === 0 ? (
            <p className="text-[11px] text-text-muted">
              {situation.cluster_count < 2
                ? 'This Situation holds a single narrative, so no identifier is shared.'
                : 'No shared identifier was found across these narratives.'}
            </p>
          ) : (
            <div className="space-y-3">
              <IdentifierGroup
                label="Bind on their own"
                hint="Each of these alone ties the narratives together."
                identifiers={situation.binding_identifiers.filter((i) => i.binds_alone)}
                onSelect={openIdentifier}
              />
              <IdentifierGroup
                label="Also shared"
                hint="Too common to bind alone, such as a news domain; they only add to a join."
                identifiers={situation.binding_identifiers.filter((i) => !i.binds_alone)}
                onSelect={openIdentifier}
              />
            </div>
          )}
        </section>

        <div className="grid gap-6 lg:grid-cols-[minmax(0,1fr)_minmax(0,1fr)] items-start">
          <SituationTimeline
            entries={situation.timeline}
            undatedItemCount={situation.undated_item_count}
            undatedSignalCount={situation.undated_signal_count}
            selectedSignalId={selectedSignalId}
            onSelect={(entry) => setSelectedSignalId(entry.signal_id)}
          />
          <div className="lg:sticky lg:top-0">
            {selectedSignalId ? (
              <SituationEvidencePanel
                topicId={topicId}
                situationId={situationId}
                signalId={selectedSignalId}
              />
            ) : (
              <p className="rounded-lg border border-dashed border-anveshak-border p-4 text-[11px] text-text-muted">
                Select a timeline entry to see the content items behind it, with their sources and
                credibility.
              </p>
            )}
          </div>
        </div>

        <section aria-label="Narratives">
          <h2 className="text-[11px] font-bold text-text-muted uppercase tracking-widest mb-2">
            Narratives
          </h2>
          <ul className="space-y-1">
            {situation.narratives.map((narrative) => (
              <li key={narrative.id}>
                <button
                  type="button"
                  onClick={() =>
                    provenance.push({
                      entityType: 'cluster',
                      entityId: narrative.id,
                      topicId,
                      label: narrative.label,
                    })
                  }
                  className="text-left text-xs text-text-secondary hover:text-anveshak-accent transition-colors"
                >
                  <span aria-hidden="true" className="text-text-muted mr-1.5">↳</span>
                  {narrative.label}
                </button>
              </li>
            ))}
          </ul>
        </section>
      </div>

      {provenance.isOpen && <ProvenancePanel />}
    </div>
  )
}

interface IdentifierGroupProps {
  label: string
  hint: string
  identifiers: SituationIdentifier[]
  onSelect: (identifier: SituationIdentifier) => void
}

function IdentifierGroup({ label, hint, identifiers, onSelect }: IdentifierGroupProps) {
  if (identifiers.length === 0) return null
  return (
    <div>
      <h3 className="text-[10px] font-semibold text-text-secondary uppercase tracking-wide">{label}</h3>
      <p className="text-[10px] text-text-muted mb-1.5">{hint}</p>
      <ul aria-label={label} className="flex flex-wrap gap-2">
        {identifiers.map((identifier) => (
          <li key={`${identifier.entity_type}:${identifier.entity_text}`}>
            <button
              type="button"
              onClick={() => onSelect(identifier)}
              className="inline-flex items-center gap-2 rounded-md border border-anveshak-border bg-anveshak-card px-2.5 py-1.5 text-left hover:border-anveshak-accent/60 transition-colors"
            >
              <span className="text-[10px] uppercase tracking-wide text-text-muted">
                {spacedName(identifier.entity_type)}
              </span>
              <span className="font-mono text-xs text-text-primary">{identifier.entity_text}</span>
              <span className="text-[10px] text-text-muted">in {identifier.cluster_count} narratives</span>
            </button>
          </li>
        ))}
      </ul>
    </div>
  )
}
