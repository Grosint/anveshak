/**
 * Situation contracts - issues #60, #62, #63.
 *
 * Seam 10: Backend Pydantic → Frontend TypeScript interface.
 *
 * Compile-time only, type-checked by `tsc -p tsconfig.contracts.json` during
 * `npm run build`. The fixtures are the routes' real responses, written by
 * tests/integration/test_situation_binding_pipeline.py and
 * tests/integration/test_situation_detail_pipeline.py, so a field the server
 * stops sending, or starts sending under another name, fails the build here.
 */
import { describe, it, expectTypeOf } from 'vitest'
import type { SituationDetail, SituationEvidence, SituationSummary } from '../../api/situations'
import situationsFixture from '../fixtures/situations.json'
import namedFixture from '../fixtures/situations_named.json'
import detailFixture from '../fixtures/situation_detail.json'
import evidenceFixture from '../fixtures/situation_evidence.json'

describe('SituationSummary contract', () => {
  it('has exactly the fields the API returns', () => {
    expectTypeOf<Omit<SituationSummary, 'labels'>>().toEqualTypeOf<{
      id: string
      topic_id: string
      name: string | null
      named_at: string | null
      former_names: { name: string; named_at: string; superseded_at: string }[]
      cluster_count: number
      independent_source_count: number
      created_at: string
      narratives: { id: string; label: string }[]
    }>()
  })

  it('accepts the response the server actually produced', () => {
    const fromServer: SituationSummary[] = situationsFixture
    expectTypeOf(fromServer).toEqualTypeOf<SituationSummary[]>()
    const named: SituationSummary[] = namedFixture
    expectTypeOf(named).toEqualTypeOf<SituationSummary[]>()
  })
})

describe('SituationDetail contract', () => {
  it('adds exactly the arc to the listed fields', () => {
    expectTypeOf<Omit<SituationDetail, keyof SituationSummary>>().toEqualTypeOf<{
      timeline: {
        signal_id: string
        signal_type: string
        description: string
        cluster_id: string
        published_at: string
        earliest_published_at: string
        evidence_item_count: number
      }[]
      undated_item_count: number
      undated_signal_count: number
      binding_identifiers:
        | { entity_type: string; entity_text: string; cluster_count: number; binds_alone: boolean }[]
        | null
    }>()
  })

  it('accepts the responses the server actually produced', () => {
    const detail: SituationDetail = detailFixture
    expectTypeOf(detail).toEqualTypeOf<SituationDetail>()
    const evidence: SituationEvidence = evidenceFixture
    expectTypeOf(evidence).toEqualTypeOf<SituationEvidence>()
  })
})
