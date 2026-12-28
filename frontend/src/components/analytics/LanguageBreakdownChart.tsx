import { ResponsiveContainer, BarChart, Bar, XAxis, YAxis, Tooltip } from 'recharts'

// Hardcoded hex — Recharts can't resolve CSS var()
const BAR_COLOR = '#14b8a6' // teal
// Hover band behind the active row. Recharts defaults to light grey, which
// glares on the dark card; this is the slate-700 the tooltip border uses.
const CURSOR_FILL = '#334155'

// Every language gets a labelled row, so the chart grows with the row count
// instead of letting Recharts drop labels to fit a fixed height.
const ROW_HEIGHT = 18
const AXIS_HEIGHT = 40
const MIN_HEIGHT = 176

interface LanguageBreakdownChartProps {
  data: { language: string; count: number }[]
}

export function LanguageBreakdownChart({ data }: LanguageBreakdownChartProps) {
  const sorted = [...data].sort((a, b) => b.count - a.count)
  const height = Math.max(MIN_HEIGHT, sorted.length * ROW_HEIGHT + AXIS_HEIGHT)

  return (
    <div className="bg-anveshak-card border border-anveshak-border rounded-lg p-4">
      <h2 className="text-sm font-semibold text-text-secondary uppercase tracking-wide mb-3">
        Content by Language
      </h2>
      <div style={{ height }}>
        {sorted.length === 0 ? (
          <div className="flex items-center justify-center h-full text-xs text-text-muted">
            No language data
          </div>
        ) : (
          <ResponsiveContainer width="100%" height={height}>
            <BarChart data={sorted} layout="vertical" margin={{ left: 5, right: 20 }}>
              <XAxis type="number" tick={{ fontSize: 10, fill: '#94a3b8' }} allowDecimals={false} />
              <YAxis
                type="category"
                dataKey="language"
                interval={0}
                tick={{ fontSize: 10, fill: '#94a3b8' }}
                width={50}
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
              <Bar dataKey="count" fill={BAR_COLOR} radius={[0, 4, 4, 0]} />
            </BarChart>
          </ResponsiveContainer>
        )}
      </div>
    </div>
  )
}
