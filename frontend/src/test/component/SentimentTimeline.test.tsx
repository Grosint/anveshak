/**
 * Sentiment Timeline chart — issue #29.
 *
 * Covers rendering, the empty state, and the excluded-items footnote. The
 * footnote is the point of the publication-time work: an analyst who cannot
 * see how much was excluded cannot judge the chart.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { cloneElement } from 'react'
import { render, screen, waitFor, fireEvent } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { SentimentTimeline } from '../../components/intelligence/SentimentTimeline'

const mockGet = vi.fn()
vi.mock('../../api/timeline', () => ({
  timelineApi: { get: (...args: any[]) => mockGet(...args) },
}))

// Recharts measures its container, which jsdom reports as zero. Handing the
// chart a fixed size, as ResponsiveContainer would, makes it draw its SVG.
// Bars and line dots are drawn at their final geometry only once the entry
// animation finishes, which never happens under jsdom, so it is switched off.
vi.mock('recharts', async () => {
  const actual = await vi.importActual<any>('recharts')
  for (const series of [actual.Bar, actual.Line]) {
    series.defaultProps = { ...series.defaultProps, isAnimationActive: false }
  }
  return {
    ...actual,
    ResponsiveContainer: ({ children }: any) => (
      <div style={{ width: 800, height: 300 }}>
        {cloneElement(children, { width: 800, height: 300 })}
      </div>
    ),
  }
})

function makeTimeline(overrides = {}) {
  return {
    topic_id: 'topic-1',
    bucket: 'day',
    days: 90,
    as_percentage: false,
    buckets: [
      {
        bucket: '2026-03-01',
        supporting: 12,
        opposing: 4,
        neutral: 2,
        unsupported_language: 1,
        unscored: 0,
        total: 19,
        mean_hostility: 0.22,
        hostility_sample_count: 18,
      },
      {
        bucket: '2026-03-02',
        supporting: 9,
        opposing: 18,
        neutral: 3,
        unsupported_language: 0,
        unscored: 0,
        total: 30,
        mean_hostility: 0.48,
        hostility_sample_count: 30,
      },
    ],
    excluded_no_publication_time: 0,
    constrained_platforms: [],
    ...overrides,
  }
}

function renderTimeline() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } })
  return render(
    <QueryClientProvider client={client}>
      <SentimentTimeline topicId="topic-1" />
    </QueryClientProvider>,
  )
}

beforeEach(() => {
  mockGet.mockReset()
})

describe('Rendering', () => {
  it('renders the chart when there is data', async () => {
    mockGet.mockResolvedValue(makeTimeline())
    renderTimeline()
    await waitFor(() => expect(screen.getByText('Supporting')).toBeInTheDocument())
    expect(screen.getByLabelText('Sentiment timeline')).toBeInTheDocument()
    expect(screen.getByText('Opposing')).toBeInTheDocument()
  })

  it('overlays mean hostility', async () => {
    mockGet.mockResolvedValue(makeTimeline())
    renderTimeline()
    await waitFor(() => expect(screen.getByText('Mean hostility')).toBeInTheDocument())
  })

  it('defaults to absolute volume', async () => {
    mockGet.mockResolvedValue(makeTimeline())
    renderTimeline()
    await waitFor(() => expect(mockGet).toHaveBeenCalled())
    expect(mockGet.mock.calls[0][1].as_percentage).toBe(false)
  })

  it('offers a percentage view', async () => {
    mockGet.mockResolvedValue(makeTimeline())
    renderTimeline()
    await waitFor(() => expect(screen.getByText('Percentage')).toBeInTheDocument())
    fireEvent.click(screen.getByText('Percentage'))
    await waitFor(() =>
      expect(mockGet.mock.calls.at(-1)?.[1].as_percentage).toBe(true),
    )
  })

  it('changes the range', async () => {
    mockGet.mockResolvedValue(makeTimeline())
    renderTimeline()
    await waitFor(() => expect(screen.getByText('30d')).toBeInTheDocument())
    fireEvent.click(screen.getByText('30d'))
    await waitFor(() => expect(mockGet.mock.calls.at(-1)?.[1].days).toBe(30))
  })
})

describe('Empty state', () => {
  it('says nothing is scored yet rather than drawing an empty chart', async () => {
    mockGet.mockResolvedValue(makeTimeline({ buckets: [] }))
    renderTimeline()
    await waitFor(() =>
      expect(screen.getByText(/No scored content with a publication time/i)).toBeInTheDocument(),
    )
  })
})

describe('Excluded items footnote', () => {
  it('reports items with no publication time', async () => {
    mockGet.mockResolvedValue(makeTimeline({ excluded_no_publication_time: 47 }))
    renderTimeline()
    await waitFor(() => expect(screen.getByText(/47 items excluded/)).toBeInTheDocument())
  })

  it('explains why they are excluded rather than plotted', async () => {
    mockGet.mockResolvedValue(makeTimeline({ excluded_no_publication_time: 47 }))
    renderTimeline()
    await waitFor(() =>
      expect(screen.getByText(/collection artefact/i)).toBeInTheDocument(),
    )
  })

  it('shows no footnote when nothing was excluded', async () => {
    mockGet.mockResolvedValue(makeTimeline({ excluded_no_publication_time: 0 }))
    renderTimeline()
    await waitFor(() => expect(screen.getByText('Supporting')).toBeInTheDocument())
    expect(screen.queryByText(/items excluded/)).not.toBeInTheDocument()
  })
})

describe('Data availability', () => {
  it('labels the portion constrained by a platform search window', async () => {
    mockGet.mockResolvedValue(
      makeTimeline({
        constrained_platforms: [
          { platform: 'twitter', earliest_published_at: '2026-02-25T00:00:00Z', item_count: 40 },
        ],
      }),
    )
    renderTimeline()
    await waitFor(() =>
      expect(screen.getByText(/missing data, not/i)).toBeInTheDocument(),
    )
    expect(screen.getByText(/twitter 2026-02-25/)).toBeInTheDocument()
  })
})

describe('Unscored volume', () => {
  it('keys the not-yet-scored band', async () => {
    mockGet.mockResolvedValue(makeTimeline())
    renderTimeline()
    await waitFor(() => expect(screen.getByText('Not yet scored')).toBeInTheDocument())
  })

  it('keys the unsupported-language band', async () => {
    mockGet.mockResolvedValue(makeTimeline())
    renderTimeline()
    await waitFor(() => expect(screen.getByText('Unsupported language')).toBeInTheDocument())
  })

  // The failure this guards against: scoring lags collection, so a bucket can
  // be entirely unscored. Plotting only the scored series drew such a bucket as
  // a short bar, which reads as low activity rather than as absent analysis.
  it('draws a bucket whose volume is entirely unscored', async () => {
    mockGet.mockResolvedValue(
      makeTimeline({
        buckets: [
          {
            bucket: '2026-03-01',
            supporting: 0,
            opposing: 0,
            neutral: 0,
            unsupported_language: 0,
            unscored: 309,
            total: 309,
            mean_hostility: null,
            hostility_sample_count: 0,
          },
        ],
      }),
    )
    renderTimeline()
    await waitFor(() => expect(screen.getByText('Not yet scored')).toBeInTheDocument())
    // The empty state must not win: there is volume here, it is just unscored.
    expect(
      screen.queryByText(/No scored content with a publication time/i),
    ).not.toBeInTheDocument()
    // Recharts draws no SVG under jsdom, so the series key is the only
    // assertable evidence that a band is plotted. Every band is keyed, which
    // is what tells the analyst the bar is unscored volume and not silence.
    for (const label of ['Supporting', 'Opposing', 'Neutral', 'Unsupported language', 'Not yet scored']) {
      expect(screen.getByText(label)).toBeInTheDocument()
    }
  })
})

// Issue #79. The x-axis is categorical, so a day with no content took no
// space and a five-week gap collapsed into two neighbouring dates.
describe('Gaps in the data', () => {
  function dayWith(at: string) {
    return {
      bucket: at,
      supporting: 5,
      opposing: 3,
      neutral: 1,
      unsupported_language: 0,
      unscored: 0,
      total: 9,
      mean_hostility: 0.3,
      hostility_sample_count: 9,
    }
  }

  beforeEach(() => {
    vi.useFakeTimers({ toFake: ['Date'] })
    vi.setSystemTime(new Date('2026-09-12T12:00:00Z'))
  })

  afterEach(() => {
    vi.useRealTimers()
  })

  function axisTicks(container: HTMLElement): string[] {
    return Array.from(
      container.querySelectorAll('.recharts-xAxis .recharts-cartesian-axis-tick-value'),
    ).map((tick) => tick.textContent ?? '')
  }

  it('draws a multi-week gap at its true width', async () => {
    mockGet.mockResolvedValue(
      makeTimeline({
        buckets: [
          dayWith('2026-07-29T00:00:00Z'),
          dayWith('2026-07-30T00:00:00Z'),
          dayWith('2026-09-08T00:00:00Z'),
        ],
      }),
    )
    const { container } = renderTimeline()
    await waitFor(() => expect(axisTicks(container).length).toBeGreaterThan(0))

    // One bar per day with data, taken from one series of the stack.
    const bars = Array.from(
      container.querySelectorAll('.recharts-bar-rectangle path[name="Supporting"]'),
    ).map((bar) => Number(bar.getAttribute('x')))
    expect(bars).toHaveLength(3)
    const [july29, july30, september8] = bars
    const oneDay = july30 - july29
    expect(oneDay).toBeGreaterThan(0)
    // 07-30 to 09-08 is 40 days, so it takes 40 days of axis.
    expect(september8 - july30).toBeCloseTo(40 * oneDay, 3)
  })

  it('spaces axis labels evenly', async () => {
    mockGet.mockResolvedValue(
      makeTimeline({
        buckets: [dayWith('2026-07-30T00:00:00Z'), dayWith('2026-09-08T00:00:00Z')],
      }),
    )
    const { container } = renderTimeline()
    await waitFor(() => expect(axisTicks(container).length).toBeGreaterThan(0))
    const days = axisTicks(container).map((tick) => Date.parse(`2026-${tick}T00:00:00Z`))
    expect(days.length).toBeGreaterThan(2)
    const steps = new Set(days.slice(1).map((day, i) => day - days[i]))
    expect(steps.size).toBe(1)
  })

  it('dates axis labels with the year when the range crosses one', async () => {
    vi.setSystemTime(new Date('2027-01-10T12:00:00Z'))
    mockGet.mockResolvedValue(
      makeTimeline({
        buckets: [dayWith('2026-12-20T00:00:00Z'), dayWith('2027-01-05T00:00:00Z')],
      }),
    )
    const { container } = renderTimeline()
    await waitFor(() => expect(axisTicks(container).length).toBeGreaterThan(0))
    const ticks = axisTicks(container)
    expect(ticks[0]).toMatch(/^2026-\d{2}-\d{2}$/)
    expect(ticks.at(-1)).toMatch(/^2027-\d{2}-\d{2}$/)
  })

  it('does not draw the hostility line across a gap', async () => {
    mockGet.mockResolvedValue(
      makeTimeline({
        buckets: [dayWith('2026-07-30T00:00:00Z'), dayWith('2026-09-08T00:00:00Z')],
      }),
    )
    const { container } = renderTimeline()
    await waitFor(() => expect(axisTicks(container).length).toBeGreaterThan(0))
    // A line from 07-30 to 09-08 would invent five weeks of hostility.
    // Each isolated reading is drawn as a dot instead.
    const line = container.querySelector('.recharts-line-curve')
    expect(line?.getAttribute('d') ?? '').not.toMatch(/L/)
    expect(container.querySelectorAll('.recharts-line-dot')).toHaveLength(2)
  })
})
