/**
 * Situation contracts - issues #60, #62, #63, #64.
 *
 * Seam 10: Backend Pydantic → Frontend TypeScript interface.
 *
 * Compile-time only, type-checked by `tsc -p tsconfig.contracts.json` during
 * `npm run build`. The fixtures are the routes' real responses, written by
 * tests/integration/test_situation_binding_pipeline.py and
 * tests/integration/test_situation_detail_pipeline.py, so a field the server
 * stops sending, or starts sending under another name, fails the build here.
 *
 * A JSON import widens phase to string, so the fixtures are checked against
 * the types without it, and phase is checked against every value the badge
 * can render.
 */
import { describe, it, expect, expectTypeOf } from 'vitest'
import type {
  SituationDetail,
  SituationEvidence,
  SituationPhase,
  SituationSummary,
} from '../../api/situations'
import { SITUATION_PHASES } from '../../components/situations/phases'
import situationsFixture from '../fixtures/situations.json'
import namedFixture from '../fixtures/situations_named.json'
import signalledFixture from '../fixtures/situations_signalled.json'
import detailFixture from '../fixtures/situation_detail.json'
import noCallFixture from '../fixtures/situation_detail_no_call.json'
import evidenceFixture from '../fixtures/situation_evidence.json'

type WithoutPhase<T> = Omit<T, 'phase'>

function withoutPhase<T extends { phase: string }>(fixture: T): Omit<T, 'phase'> {
  expect(SITUATION_PHASES).toContain(fixture.phase)
  const { phase: _phase, ...rest } = fixture
  return rest
}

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
      phase: SituationPhase
      unacknowledged_signal_count: number
      warning: {
        stated_date: string
        first_stated_at: string
        warning_time_days: number
        observed_for_days: number | null
      } | null
      created_at: string
      narratives: { id: string; label: string }[]
    }>()
  })

  it('accepts the response the server actually produced', () => {
    const fromServer: WithoutPhase<SituationSummary>[] = situationsFixture.map(withoutPhase)
    expectTypeOf(fromServer).toEqualTypeOf<WithoutPhase<SituationSummary>[]>()
    const named: WithoutPhase<SituationSummary>[] = namedFixture.map(withoutPhase)
    expectTypeOf(named).toEqualTypeOf<WithoutPhase<SituationSummary>[]>()
    const signalled: WithoutPhase<SituationSummary>[] = signalledFixture.map(withoutPhase)
    expectTypeOf(signalled).toEqualTypeOf<WithoutPhase<SituationSummary>[]>()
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
    const detail: WithoutPhase<SituationDetail> = withoutPhase(detailFixture)
    expectTypeOf(detail).toEqualTypeOf<WithoutPhase<SituationDetail>>()
    const noCall: WithoutPhase<SituationDetail> = withoutPhase(noCallFixture)
    expectTypeOf(noCall).toEqualTypeOf<WithoutPhase<SituationDetail>>()
    const evidence: SituationEvidence = evidenceFixture
    expectTypeOf(evidence).toEqualTypeOf<SituationEvidence>()
  })
})
