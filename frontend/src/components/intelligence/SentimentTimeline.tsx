import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import {
  Bar,
  CartesianGrid,
  ComposedChart,
  Line,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts'
import { timelineApi, type TimelineBucket } from '../../api/timeline'
import { fillTimelineGaps, isIsolatedReading } from '../../lib/domain'
import { Spinner } from '../ui/Spinner'

/**
 * Sentiment Timeline — issue #29.
 *
 * Supporting and opposing volume as separate series, with mean hostility on
 * a secondary axis. Two diverging volume curves show polarisation; a rising
 * hostility line shows escalation independent of which side is growing.
 *
 * Absolute volume is the default so a volume explosion is never hidden by
 * normalisation. Items with no publication time are excluded from the plot
 * and reported as a footnote, because a collection artefact plotted at
 * today's date would read as a spike.
 */

const DAY_OPTIONS = [14, 30, 90, 180, 365] as const

// Bucket keys are ISO timestamps at midnight UTC. Only the date part carries
// meaning, so the time is never shown. Month and day alone are ambiguous once
// the range crosses a new year, so the year is added then, and fewer labels
// are drawn to make room for it.
function formatAxisDate(bucket: string): string {
  return bucket.slice(5, 10)
}

function formatFullDate(bucket: string): string {
  return bucket.slice(0, 10)
}

// Every bucket is a category, so a 90-day range has 91 of them. Recharts'
// default thinning picks ticks unevenly to keep the last one, which reads as
// irregular spacing on an axis whose point is that spacing means time. A
// fixed step keeps the labels evenly spaced.
const MAX_AXIS_TICKS = 12
const MAX_AXIS_TICKS_WITH_YEAR = 8

function xAxisTickProps(buckets: TimelineBucket[]): {
  tickFormatter: (bucket: string) => string
  interval: number
} {
  const first = buckets[0]?.bucket.slice(0, 4)
  const last = buckets[buckets.length - 1]?.bucket.slice(0, 4)
  const crossesYear = first !== last
  const maxTicks = crossesYear ? MAX_AXIS_TICKS_WITH_YEAR : MAX_AXIS_TICKS
  return {
    tickFormatter: crossesYear ? formatFullDate : formatAxisDate,
    interval: Math.max(0, Math.ceil(buckets.length / maxTicks) - 1),
  }
}

// Hostility shares the tooltip with three volume counts. Left unformatted it
// prints full float precision next to integers, which reads as a data error.
function formatTooltipValue(value: number | string, name: string): [string, string] {
  if (name === 'Mean hostility') {
    return [typeof value === 'number' ? value.toFixed(2) : '-', name]
  }
  return [String(value), name]
}

// Recharts renders a legend poorly past a handful of series, and the point
// here is the divergence between the first two.
const SCORED_SERIES = [
  { key: 'supporting', label: 'Supporting', colour: 'var(--chart-1, #3b82f6)' },
  { key: 'opposing', label: 'Opposing', colour: 'var(--chart-2, #f59e0b)' },
  { key: 'neutral', label: 'Neutral', colour: 'var(--chart-3, #6b7280)' },
] as const

// Collected but not scored. Stacked above the scored bands and deliberately
// desaturated, because leaving them off the chart understates volume: a bucket
// where scoring has not run yet would draw as a short bar and read as quiet.
// The whole point of separating stance from hostility is to let an analyst see
// which part of the chart to distrust, which needs these plotted, not hidden.
const UNSCORED_SERIES = [
  {
    key: 'unsupported_language',
    label: 'Unsupported language',
    colour: 'var(--chart-5, #4c1d95)',
  },
  { key: 'unscored', label: 'Not yet scored', colour: 'var(--chart-6, #334155)' },
] as const

const ALL_SERIES = [...SCORED_SERIES, ...UNSCORED_SERIES] as const

const HOSTILITY_COLOUR = 'var(--chart-4, #ef4444)'

interface HostilityDotProps {
  cx?: number
  cy?: number
  index: number
}

// Dots only the readings the broken line cannot draw. See isIsolatedReading.
function hostilityDot(buckets: TimelineBucket[]) {
  return function HostilityDot({ cx, cy, index }: HostilityDotProps) {
    if (!isIsolatedReading(buckets, index) || cx == null || cy == null) return <g key={index} />
    return (
      <circle
        key={index}
        className="recharts-line-dot"
        cx={cx}
        cy={cy}
        r={2.5}
        fill={HOSTILITY_COLOUR}
      />
    )
  }
}

export function SentimentTimeline({ topicId }: { topicId: string }) {
  const [days, setDays] = useState<number>(90)
  const [asPercentage, setAsPercentage] = useState(false)

  const { data, isLoading } = useQuery({
    queryKey: ['sentiment-timeline', topicId, days, asPercentage],
    queryFn: () => timelineApi.get(topicId, { days, as_percentage: asPercentage }),
    staleTime: 60_000,
  })

  // Every day or week in the range gets a bucket, so a gap in the data
  // takes its true width on the axis rather than collapsing.
  const buckets = data
    ? fillTimelineGaps(data.buckets, data.bucket, { days: data.days, now: new Date() })
    : []
  const hasData = buckets.length > 0

  return (
    <section aria-label="Sentiment timeline">
      <div className="flex items-center justify-between gap-3 mb-2 flex-wrap">
        <h2 className="text-[11px] font-bold text-text-muted uppercase tracking-widest">
          Sentiment timeline
        </h2>
        <div className="flex items-center gap-1.5">
          {DAY_OPTIONS.map((option) => (
            <button
              key={option}
              type="button"
              onClick={() => setDays(option)}
              aria-pressed={days === option}
              className={`px-2 py-0.5 rounded text-[10px] font-medium transition-colors ${
                days === option
                  ? 'bg-anveshak-accent/20 text-anveshak-accent'
                  : 'text-text-muted hover:text-text-primary'
              }`}
            >
              {option}d
            </button>
          ))}
          <button
            type="button"
            onClick={() => setAsPercentage((current) => !current)}
            aria-pressed={asPercentage}
            className="px-2 py-0.5 rounded text-[10px] font-medium text-text-muted hover:text-text-primary"
          >
            {asPercentage ? 'Absolute' : 'Percentage'}
          </button>
        </div>
      </div>

      {/* Series key in the DOM rather than inside the chart. Recharts renders
          its legend from measured layout, which makes it unreadable at narrow
          widths and invisible to a screen reader. */}
      {hasData && (
        <ul className="flex flex-wrap gap-3 mb-1.5" aria-label="Series key">
          {[
            ...ALL_SERIES,
            { key: 'mean_hostility', label: 'Mean hostility', colour: HOSTILITY_COLOUR },
          ].map(
            (series) => (
              <li key={series.key} className="flex items-center gap-1.5 text-[10px] text-text-secondary">
                <span
                  aria-hidden="true"
                  className="inline-block w-2 h-2 rounded-sm"
                  style={{ backgroundColor: series.colour }}
                />
                {series.label}
              </li>
            ),
          )}
        </ul>
      )}

      {isLoading ? (
        <div className="py-8"><Spinner label="Loading timeline..." /></div>
      ) : !hasData ? (
        <p className="text-[11px] text-text-muted py-6">
          No scored content with a publication time in this range yet.
        </p>
      ) : (
        <div className="h-64">
          <ResponsiveContainer width="100%" height="100%">
            <ComposedChart data={buckets} margin={{ top: 8, right: 8, bottom: 0, left: -16 }}>
              <CartesianGrid strokeDasharray="3 3" stroke="var(--chart-grid, #1f2937)" />
              {/* Buckets arrive as full ISO timestamps. Rendered raw they are
                  wide enough that Recharts drops most of the ticks, so only the
                  month and day are shown on the axis and the full date is kept
                  for the tooltip. */}
              <XAxis
                dataKey="bucket"
                tick={{ fontSize: 10, fill: '#94a3b8' }}
                {...xAxisTickProps(buckets)}
              />
              <YAxis
                yAxisId="volume"
                tick={{ fontSize: 10, fill: '#94a3b8' }}
                allowDecimals={false}
              />
              {/* Hostility is 0.0 to 1.0 and belongs on its own axis, or the
                  volume curves flatten it into the baseline. */}
              <YAxis
                yAxisId="hostility"
                orientation="right"
                domain={[0, 1]}
                tick={{ fontSize: 10, fill: '#94a3b8' }}
              />
              <Tooltip
                contentStyle={{
                  backgroundColor: '#0f172a',
                  border: '1px solid #334155',
                  borderRadius: '6px',
                  fontSize: '11px',
                }}
                labelStyle={{ color: '#94a3b8' }}
                labelFormatter={formatFullDate}
                formatter={formatTooltipValue}
              />
              {ALL_SERIES.map((series) => (
                <Bar
                  key={series.key}
                  yAxisId="volume"
                  dataKey={series.key}
                  name={series.label}
                  stackId="volume"
                  fill={series.colour}
                />
              ))}
              <Line
                yAxisId="hostility"
                type="monotone"
                dataKey="mean_hostility"
                name="Mean hostility"
                stroke={HOSTILITY_COLOUR}
                dot={hostilityDot(buckets)}
              />
            </ComposedChart>
          </ResponsiveContainer>
        </div>
      )}

      <div className="mt-2 space-y-1">
        {data && data.excluded_no_publication_time > 0 && (
          <p className="text-[10px] text-text-muted">
            {data.excluded_no_publication_time} items excluded: the platform gave no
            publication time, so plotting them would put a collection artefact on the chart.
          </p>
        )}
        {data && data.constrained_platforms.length > 0 && (
          <p className="text-[10px] text-signal-med">
            History before{' '}
            {data.constrained_platforms
              .map((p) => `${p.platform} ${(p.earliest_published_at ?? '').slice(0, 10)}`)
              .join(', ')}{' '}
            is limited by that platform's search window. A gap there is missing data, not
            silence.
          </p>
        )}
      </div>
    </section>
  )
}
