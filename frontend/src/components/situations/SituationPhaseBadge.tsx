import type { SituationPhase } from '../../api/situations'
import { Badge } from '../ui/Badge'
import { PHASES } from './phases'

/** A Situation's phase as a badge, with what the phase means on hover (#64). */
export function SituationPhaseBadge({ phase }: { phase: SituationPhase }) {
  const { label, variant, hint } = PHASES[phase]
  return (
    <span title={hint} className="inline-flex">
      <Badge variant={variant} aria-label="Situation phase">
        {label}
      </Badge>
    </span>
  )
}
