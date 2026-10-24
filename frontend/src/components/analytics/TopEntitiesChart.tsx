import { ResponsiveContainer, BarChart, Bar, XAxis, YAxis, Tooltip, Text } from 'recharts'
import type { TextProps } from 'recharts'

// Hardcoded hex — Recharts can't resolve CSS var()
const BAR_COLOR = '#8b5cf6' // purple accent
// Hover band behind the active row. Recharts defaults to light grey, which
// glares on the dark card; this is the slate-700 the tooltip border uses.
const CURSOR_FILL = '#334155'

// Recharts wraps a tick wider than the axis onto a second line, where it
// collides with the next row. At the 10px tick font, MAX_LABEL_CHARS fits
// on one line inside AXIS_WIDTH.
const AXIS_WIDTH = 130
const MAX_LABEL_CHARS = 17
const CHART_HEIGHT = 256

interface TopEntitiesChartProps {
  data: { entity_type: string; entity_text: string; mention_count: number }[]
}

function truncateLabel(name: string): string {
  return name.length > MAX_LABEL_CHARS ? name.slice(0, MAX_LABEL_CHARS - 1) + '…' : name
}

// The axis is keyed on the full entity name, so the bar tooltip names it in
// full. Only the drawn label is shortened, and its <title> keeps the full
// name readable when the analyst hovers the label itself.
// Recharts fills in payload when it clones the tick for each category.
function EntityTick({ payload, ...props }: TextProps & { payload?: { value: string } }) {
  const name = payload?.value ?? ''
  return (
    <g>
      <title>{name}</title>
      <Text {...props} className="recharts-cartesian-axis-tick-value">
        {truncateLabel(name)}
      </Text>
    </g>
  )
}

export function TopEntitiesChart({ data }: TopEntitiesChartProps) {
  const top15 = data.slice(0, 15).map((d) => ({
    name: d.entity_text,
    count: d.mention_count,
    type: d.entity_type,
  }))

  return (
    <div className="bg-anveshak-card border border-anveshak-border rounded-lg p-4">
      <h2 className="text-sm font-semibold text-text-secondary uppercase tracking-wide mb-3">
        Top Entities
      </h2>
      <div style={{ height: CHART_HEIGHT }}>
        {top15.length === 0 ? (
          <div className="flex items-center justify-center h-full text-xs text-text-muted">
            No entities extracted yet
          </div>
        ) : (
          <ResponsiveContainer width="100%" height={CHART_HEIGHT}>
            <BarChart data={top15} layout="vertical" margin={{ left: 5, right: 20, top: 0, bottom: 0 }}>
              <XAxis type="number" tick={{ fontSize: 10, fill: '#94a3b8' }} allowDecimals={false} />
              <YAxis
                type="category"
                dataKey="name"
                interval={0}
                tick={<EntityTick fontSize={10} fill="#94a3b8" />}
                width={AXIS_WIDTH}
                tickLine={false}
                axisLine={false}
              />
              <Tooltip
                cursor={{ fill: CURSOR_FILL, fillOpacity: 0.4 }}
                contentStyle={{
                  backgroundColor: '#0f172a',
                  border: '1px solid #334155',
                  borderRadius: 6,
                  fontSize: 12,
                }}
              />
              <Bar dataKey="count" name="Mentions" fill={BAR_COLOR} radius={[0, 4, 4, 0]} />
            </BarChart>
          </ResponsiveContainer>
        )}
      </div>
    </div>
  )
}
