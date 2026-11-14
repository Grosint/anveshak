import api from './client'
import type { components } from './generated/schema'

// Generated from the API's OpenAPI schema by `make gen-api-types`, never
// written by hand.
export type DeploymentInfo = components['schemas']['DeploymentInfo']

export const deploymentApi = {
  /** Environment and LLM provider. Unauthenticated, so the login page reads it too. */
  get: () => api.get<DeploymentInfo>('/api/v1/deployment').then((r) => r.data),
}
