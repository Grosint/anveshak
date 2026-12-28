import { useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { differenceInDays, differenceInHours, format } from 'date-fns'
import { provenanceApi, type FlowNode, type FlowEdge } from '../../api/provenance'
import { PlatformBadge } from '../content/PlatformBadge'
import { displaySourceName } from '../../lib/domain'
import { Spinner } from '../ui/Spinner'
import { EmptyState } from '../ui/EmptyState'

// One row per source, ranked by first publication. The provenance panel is
// about 390px wide, so a free-form graph layout cannot place 10 readable names
// side by side (issue #68). Rows never collide, and the canvas is exactly as
// tall as its rows.
const ROW_HEIGHT = 26
const DOT_COLUMN = 16
const DOT_MIN_RADIUS = 3
const DOT_MAX_RADIUS = 6
// Shared-identifier arcs bow left into a gutter, deeper the more rows they span.
const ARC_DEPTH_PER_ROW = 4
const GUTTER_MAX = 48

type ArcState = 'idle' | 'active' | 'dimmed'

const ARC_OPACITY: Record<ArcState, number> = { idle: 0.45, active: 1, dimmed: 0.1 }

interface Arc {
  key: string
  source: FlowNode
  target: FlowNode
  from: number
  to: number
  sharedCount: number
}

function gapLabel(previous: FlowNode, current: FlowNode): string {
  const prev = new Date(previous.first_seen)
  const cur = new Date(current.first_seen)
  const days = differenceInDays(cur, prev)
  return days >= 1 ? `+${days}d` : `+${differenceInHours(cur, prev)}h`
}

function arcDepth(span: number): number {
  return Math.min(GUTTER_MAX, ARC_DEPTH_PER_ROW * span)
}

function rowCentre(index: number): number {
  return index * ROW_HEIGHT + ROW_HEIGHT / 2
}

function buildArcs(nodes: FlowNode[], sharedEdges: FlowEdge[]): Arc[] {
  const rowOf = new Map(nodes.map((n, i) => [n.id, i]))
  const arcs: Arc[] = []
  sharedEdges.forEach((e, i) => {
    const a = rowOf.get(e.source)
    const b = rowOf.get(e.target)
    if (a === undefined || b === undefined || a === b) return
    const [from, to] = a < b ? [a, b] : [b, a]
    arcs.push({
      key: `s-${i}`,
      source: nodes[a],
      target: nodes[b],
      from,
      to,
      // An edge exists only for a pair sharing at least one identifier.
      sharedCount: e.shared_count ?? 1,
    })
  })
  return arcs
}

function arcTitle(arc: Arc): string {
  const noun = arc.sharedCount === 1 ? 'identifier' : 'identifiers'
  return `${displaySourceName(arc.source.name)} and ${displaySourceName(arc.target.name)} share ${arc.sharedCount} ${noun}`
}

interface FlowGraphProps {
  clusterId: string
  topicId: string
}

export default function FlowGraph({ clusterId, topicId }: FlowGraphProps) {
  const [hoveredId, setHoveredId] = useState<string | null>(null)

  const { data, isLoading } = useQuery({
    queryKey: ['cluster-flow', clusterId, topicId],
    queryFn: () => provenanceApi.clusterFlow(clusterId, topicId),
    enabled: !!clusterId && !!topicId,
  })

  const nodes = useMemo(
    () =>
      [...(data?.nodes ?? [])].sort(
        (a, b) => new Date(a.first_seen).getTime() - new Date(b.first_seen).getTime(),
      ),
    [data],
  )
  const arcs = useMemo(
    () => buildArcs(nodes, data?.shared_identifier_edges ?? []),
    [nodes, data],
  )

  if (isLoading) return <Spinner label="Loading flow..." />

  if (nodes.length === 0) {
    return <EmptyState icon="🔗" title="No flow data" description="Not enough sources to show propagation." />
  }

  const maxItems = Math.max(...nodes.map((n) => n.item_count))
  const gutter = arcs.length > 0 ? Math.max(...arcs.map((a) => arcDepth(a.to - a.from))) + 2 : 0
  const dotX = gutter + DOT_COLUMN / 2
  const width = gutter + DOT_COLUMN
  const height = nodes.length * ROW_HEIGHT

  const radius = (n: FlowNode) =>
    DOT_MIN_RADIUS + (DOT_MAX_RADIUS - DOT_MIN_RADIUS) * Math.sqrt(n.item_count / Math.max(1, maxItems))

  const arcState = (arc: Arc): ArcState => {
    if (hoveredId === null) return 'idle'
    return arc.source.id === hoveredId || arc.target.id === hoveredId ? 'active' : 'dimmed'
  }

  return (
    <div>
      <div className="relative">
        <svg
          data-testid="flow-canvas"
          data-row-height={ROW_HEIGHT}
          width={width}
          height={height}
          className="absolute left-0 top-0 pointer-events-none overflow-visible"
          aria-hidden="true"
        >
          {/* Spine: order of first publication, earliest at the top */}
          {nodes.length > 1 && (
            <line
              x1={dotX}
              y1={rowCentre(0)}
              x2={dotX}
              y2={rowCentre(nodes.length - 1)}
              className="stroke-anveshak-accent"
              strokeWidth={1.5}
              opacity={0.5}
            />
          )}
          {arcs.map((arc) => {
            const y1 = rowCentre(arc.from)
            const y2 = rowCentre(arc.to)
            // A cubic with both control points at the same x peaks at 3/4 of
            // their offset, so scale up to reach the intended depth.
            const cx = dotX - (arcDepth(arc.to - arc.from) * 4) / 3
            const state = arcState(arc)
            return (
              <g key={arc.key} data-testid="flow-shared-arc" data-state={state}>
                <title>{arcTitle(arc)}</title>
                <path
                  d={`M ${dotX} ${y1} C ${cx} ${y1}, ${cx} ${y2}, ${dotX} ${y2}`}
                  fill="none"
                  className="stroke-amber-500"
                  strokeWidth={1 + Math.min(2, (arc.sharedCount - 1) * 0.5)}
                  strokeDasharray="2 2"
                  opacity={ARC_OPACITY[state]}
                />
              </g>
            )
          })}
          {nodes.map((n, i) => (
            <circle
              key={n.id}
              cx={dotX}
              cy={rowCentre(i)}
              r={radius(n)}
              className="fill-anveshak-accent stroke-anveshak-card"
              strokeWidth={1.5}
              opacity={hoveredId === null || hoveredId === n.id ? 1 : 0.6}
            />
          ))}
        </svg>

        <ol style={{ paddingLeft: width + 4 }}>
          {nodes.map((n, i) => {
            const name = displaySourceName(n.name)
            const title = `${n.name} - ${n.item_count} ${n.item_count === 1 ? 'item' : 'items'}, first seen ${format(new Date(n.first_seen), 'd MMM yyyy HH:mm')}`
            return (
              <li
                key={n.id}
                data-testid="flow-source"
                data-source-id={n.id}
                title={title}
                style={{ height: ROW_HEIGHT }}
                className={`flex items-center gap-2 text-[11px] px-1 rounded ${hoveredId === n.id ? 'bg-anveshak-card' : ''}`}
                onMouseEnter={() => setHoveredId(n.id)}
                onMouseLeave={() => setHoveredId(null)}
              >
                {/* Fixed column so names line up whatever the platform label */}
                <span className="w-[4.5rem] shrink-0">
                  <PlatformBadge platform={n.platform} />
                </span>
                <span className="text-text-primary truncate min-w-0 flex-1">{name}</span>
                <span className="text-[10px] text-text-muted font-mono shrink-0 w-6 text-right">{n.item_count}</span>
                <span className="text-[10px] text-anveshak-accent font-mono shrink-0 w-9 text-right">
                  {i > 0 ? gapLabel(nodes[i - 1], n) : ''}
                </span>
              </li>
            )
          })}
        </ol>
      </div>

      {/* Legend */}
      <div className="flex items-center gap-3 mt-2 text-[10px] text-text-muted">
        <span>Earliest first, gap since previous source</span>
        {arcs.length > 0 && (
          <span className="flex items-center gap-1">
            <span className="inline-block w-3 border-t-2 border-dotted border-amber-500" /> shared identifiers
          </span>
        )}
      </div>
    </div>
  )
}
