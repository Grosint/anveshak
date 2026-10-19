import type { SituationPhase } from '../../api/situations'

/**
 * A Situation's phase - issue #64. See ADR 0008.
 *
 * Derived by the API from which signal types appeared and when, by
 * Publication Time. There is no event phase: Anveshak observes that a date
 * was stated, never that an event occurred, so nothing here says one did.
 */
export const PHASES: Record<
  SituationPhase,
  { label: string; variant: 'accent' | 'danger' | 'warning' | 'default'; hint: string }
> = {
  forming: {
    label: 'Forming',
    variant: 'accent',
    hint: 'Active, with independent sources converging and no call naming a date ahead.',
  },
  mobilising: {
    label: 'Mobilising',
    variant: 'danger',
    hint: 'A public call states a date still ahead, or was published recently.',
  },
  quiet: {
    label: 'Quiet',
    variant: 'default',
    hint: 'No new signal and no new content published recently.',
  },
  resurgent: {
    label: 'Resurgent',
    variant: 'warning',
    hint: 'Independent sources converging again after a quiet stretch.',
  },
}

/** Every phase the API can send, held exhaustive by the record above. */
export const SITUATION_PHASES = Object.keys(PHASES) as SituationPhase[]
