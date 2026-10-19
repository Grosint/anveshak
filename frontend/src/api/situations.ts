import api from './client'
import type { components } from './generated/schema'

/**
 * Situations - issues #60, #62. See ADR 0008.
 *
 * One developing story inside a Topic, assembled from every narrative cluster
 * bound to it. Generated from the API's OpenAPI schema by `make gen-api-types`,
 * never written by hand, so renaming a field on the Pydantic model breaks the
 * build rather than silently emptying the panel.
 */
export type SituationSummary = components['schemas']['SituationSummary']
export type SituationNarrative = components['schemas']['SituationNarrative']
export type SituationFormerName = components['schemas']['SituationFormerName']

/** Separate from the topic intelligence aggregate, so neither makes the other heavier. */
export const situationKeys = {
  list: (topicId: string) => ['situations', topicId] as const,
}

export const situationsApi = {
  list: (topicId: string) =>
    api.get<SituationSummary[]>(`/api/v1/topics/${topicId}/situations`).then((r) => r.data),
  /** Queues the naming job; the new name reaches the list once the worker stores it. */
  rename: (topicId: string, situationId: string) =>
    api
      .post<void>(`/api/v1/topics/${topicId}/situations/${situationId}/rename`)
      .then(() => undefined),
}
