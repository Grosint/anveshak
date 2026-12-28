import api from './client'
import type { components } from './generated/schema'
import type { Tracker } from './trackers'

/**
 * Situations - issues #60, #62, #63, #64, #65. See ADR 0008.
 *
 * One developing story inside a Topic, assembled from every narrative cluster
 * bound to it. Generated from the API's OpenAPI schema by `make gen-api-types`,
 * never written by hand, so renaming a field on the Pydantic model breaks the
 * build rather than silently emptying the panel.
 */
export type SituationSummary = components['schemas']['SituationSummary']
export type SituationNarrative = components['schemas']['SituationNarrative']
export type SituationFormerName = components['schemas']['SituationFormerName']
export type SituationDetail = components['schemas']['SituationDetail']
export type SituationTimelineEntry = components['schemas']['SituationTimelineEntry']
export type SituationIdentifier = components['schemas']['SituationIdentifier']
export type SituationEvidence = components['schemas']['SituationEvidence']
export type SituationEvidenceItem = components['schemas']['SituationEvidenceItem']
export type SituationPhase = components['schemas']['SituationPhase']
export type SituationWarning = components['schemas']['SituationWarning']
export type PromoteSituationRequest = components['schemas']['PromoteSituationRequest']

/** Separate from the topic intelligence aggregate, so neither makes the other heavier. */
export const situationKeys = {
  list: (topicId: string) => ['situations', topicId] as const,
  detail: (topicId: string, situationId: string) =>
    ['situations', topicId, situationId] as const,
  evidence: (topicId: string, situationId: string, signalId: string) =>
    ['situations', topicId, situationId, 'evidence', signalId] as const,
}

export const situationsApi = {
  list: (topicId: string) =>
    api.get<SituationSummary[]>(`/api/v1/topics/${topicId}/situations`).then((r) => r.data),
  detail: (topicId: string, situationId: string) =>
    api
      .get<SituationDetail>(`/api/v1/topics/${topicId}/situations/${situationId}`)
      .then((r) => r.data),
  evidence: (topicId: string, situationId: string, signalId: string) =>
    api
      .get<SituationEvidence>(
        `/api/v1/topics/${topicId}/situations/${situationId}/timeline/${signalId}/evidence`,
      )
      .then((r) => r.data),
  /** Queues the naming job; the new name reaches the list once the worker stores it. */
  rename: (topicId: string, situationId: string) =>
    api
      .post<void>(`/api/v1/topics/${topicId}/situations/${situationId}/rename`)
      .then(() => undefined),
  /**
   * Opens a Case titled with the Situation's name, linked to every signal of it.
   * Refused with 409 while the Situation is unnamed.
   */
  promote: (topicId: string, situationId: string, data: Partial<PromoteSituationRequest> = {}) =>
    api
      .post<Tracker>(`/api/v1/topics/${topicId}/situations/${situationId}/promote`, data)
      .then((r) => r.data),
}
