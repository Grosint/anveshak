/**
 * Situation list contract - issue #60.
 *
 * Seam 10: Backend Pydantic → Frontend TypeScript interface.
 *
 * Compile-time only, type-checked by `tsc -p tsconfig.contracts.json` during
 * `npm run build`. The fixture is the list route's real response, written by
 * tests/integration/test_situation_binding_pipeline.py, so a field the server
 * stops sending, or starts sending under another name, fails the build here.
 */
import { describe, it, expectTypeOf } from 'vitest'
import type { SituationSummary } from '../../api/situations'
import situationsFixture from '../fixtures/situations.json'

describe('SituationSummary contract', () => {
  it('has exactly the fields the API returns', () => {
    expectTypeOf<Omit<SituationSummary, 'labels'>>().toEqualTypeOf<{
      id: string
      topic_id: string
      name: string | null
      named_at: string | null
      cluster_count: number
      independent_source_count: number
      created_at: string
      narratives: { id: string; label: string }[]
    }>()
  })

  it('accepts the response the server actually produced', () => {
    const fromServer: SituationSummary[] = situationsFixture
    expectTypeOf(fromServer).toEqualTypeOf<SituationSummary[]>()
  })
})
