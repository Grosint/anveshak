import { Badge } from '../ui/Badge'
import { deepfakeLabel, isLikelySynthetic } from '../../lib/domain'

interface SyntheticFlagProps {
  /** Deepfake probability 0.0-1.0, or null when no media was scored. */
  score: number | null | undefined
}

/**
 * Badge shown on a cluster whose highest deepfake probability crosses the flag
 * threshold. Shared by the narrative card and the provenance panel so the same
 * cluster always carries the same likelihood wording.
 */
export function SyntheticFlag({ score }: SyntheticFlagProps) {
  if (!isLikelySynthetic(score)) return null
  return <Badge variant="danger">⚠ {deepfakeLabel(score).label}</Badge>
}
