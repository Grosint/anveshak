/**
 * Tests for extracted business logic in lib/domain.ts.
 *
 * Every function tested here is the REAL implementation used by components.
 * No inline re-implementations, no drift.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import {
  qualityGateLabel,
  inferSeverity,
  confidenceVariant,
  credibilityLabel,
  deepfakeLabel,
  resolveTimeRange,
  applyClientFilters,
  feedTimestamp,
  contentDisplayText,
  NO_TEXT_EXTRACTED,
  compareByUrgency,
  resolveWorkspaceView,
  fillTimelineGaps,
  isIsolatedReading,
} from '../../lib/domain'
import type { TimelineBucket } from '../../api/timeline'
import { makeSignal, makeContentItem, makeTopic } from '../factories'

// ── inferSeverity ───────────────────────────────────────────────────────

describe('inferSeverity', () => {
  describe('independent_source_count takes priority', () => {
    it('isc >= 3 → HIGH regardless of signal_type', () => {
      expect(inferSeverity(makeSignal({ independent_source_count: 3, signal_type: 'low_volume' }))).toBe('HIGH')
      expect(inferSeverity(makeSignal({ independent_source_count: 5 }))).toBe('HIGH')
    })

    it('isc = 2 → MEDIUM regardless of signal_type', () => {
      expect(inferSeverity(makeSignal({ independent_source_count: 2, signal_type: 'critical_alert' }))).toBe('MEDIUM')
    })
  })

  describe('string matching fallback (isc < 2)', () => {
    it('CRITICAL → HIGH', () => {
      expect(inferSeverity(makeSignal({ independent_source_count: 1, signal_type: 'critical_threshold' }))).toBe('HIGH')
    })

    it('HIGH → HIGH', () => {
      expect(inferSeverity(makeSignal({ independent_source_count: 1, signal_type: 'high_velocity_spread' }))).toBe('HIGH')
    })

    it('MED → MEDIUM', () => {
      expect(inferSeverity(makeSignal({ independent_source_count: 1, signal_type: 'medium_cluster_growth' }))).toBe('MEDIUM')
    })

    it('LOW → LOW', () => {
      expect(inferSeverity(makeSignal({ independent_source_count: 1, signal_type: 'low_volume_mention' }))).toBe('LOW')
    })
  })

  describe('unknown signal types default to LOW', () => {
    it('narrative_spike (no HIGH/MED/LOW keyword) → LOW', () => {
      expect(inferSeverity(makeSignal({ independent_source_count: 1, signal_type: 'narrative_spike' }))).toBe('LOW')
    })

    it('null isc coerces to 0, unknown type → LOW', () => {
      expect(inferSeverity(makeSignal({ independent_source_count: null, signal_type: 'narrative_spike' }))).toBe('LOW')
    })

    it('isc = 0 with unknown type → LOW', () => {
      expect(inferSeverity(makeSignal({ independent_source_count: 0, signal_type: 'new_activity_burst' }))).toBe('LOW')
    })
  })

  it('case-insensitive string matching', () => {
    expect(inferSeverity(makeSignal({ independent_source_count: 0, signal_type: 'HIGH_ALERT' }))).toBe('HIGH')
    expect(inferSeverity(makeSignal({ independent_source_count: 0, signal_type: 'Medium_growth' }))).toBe('MEDIUM')
  })
})

// ── confidenceVariant ───────────────────────────────────────────────────

describe('confidenceVariant', () => {
  it('high confidence → success', () => expect(confidenceVariant(0.85)).toBe('success'))
  it('medium confidence → warning', () => expect(confidenceVariant(0.55)).toBe('warning'))
  it('low confidence → danger', () => expect(confidenceVariant(0.2)).toBe('danger'))

  describe('boundaries', () => {
    it('0.70 → success (70% rounds to 70)', () => expect(confidenceVariant(0.70)).toBe('success'))
    it('0.695 → success (rounds to 70)', () => expect(confidenceVariant(0.695)).toBe('success'))
    it('0.694 → warning (rounds to 69)', () => expect(confidenceVariant(0.694)).toBe('warning'))
    it('0.40 → warning (40% rounds to 40)', () => expect(confidenceVariant(0.40)).toBe('warning'))
    it('0.395 → warning (rounds to 40)', () => expect(confidenceVariant(0.395)).toBe('warning'))
    it('0.394 → danger (rounds to 39)', () => expect(confidenceVariant(0.394)).toBe('danger'))
  })

  it('0.0 → danger', () => expect(confidenceVariant(0.0)).toBe('danger'))
  it('1.0 → success', () => expect(confidenceVariant(1.0)).toBe('success'))
})

// ── credibilityLabel ────────────────────────────────────────────────────

describe('credibilityLabel', () => {
  it('70 → High', () => expect(credibilityLabel(70).label).toBe('High'))
  it('69 → Medium', () => expect(credibilityLabel(69).label).toBe('Medium'))
  it('40 → Medium', () => expect(credibilityLabel(40).label).toBe('Medium'))
  it('39 → Low', () => expect(credibilityLabel(39).label).toBe('Low'))
  it('0 → Low', () => expect(credibilityLabel(0).label).toBe('Low'))
  it('100 → High', () => expect(credibilityLabel(100).label).toBe('High'))

  it('returns CSS classes for each tier', () => {
    expect(credibilityLabel(80).color).toContain('cred-high')
    expect(credibilityLabel(50).color).toContain('cred-mid')
    expect(credibilityLabel(20).color).toContain('cred-low')
  })
})

// ── deepfakeLabel ───────────────────────────────────────────────────────

describe('deepfakeLabel', () => {
  it('0.0 → green, Likely authentic', () => {
    const info = deepfakeLabel(0.0)
    expect(info.label).toBe('Likely authentic')
    expect(info.color).toBe('#10b981')
  })

  it('0.29 → green (boundary)', () => {
    expect(deepfakeLabel(0.29).label).toBe('Likely authentic')
  })

  it('0.30 → amber, Inconclusive', () => {
    const info = deepfakeLabel(0.30)
    expect(info.label).toBe('Inconclusive')
    expect(info.color).toBe('#f59e0b')
  })

  it('0.69 → amber (boundary)', () => {
    expect(deepfakeLabel(0.69).label).toBe('Inconclusive')
  })

  it('0.70 → red, Likely synthetic', () => {
    const info = deepfakeLabel(0.70)
    expect(info.label).toBe('Likely synthetic')
    expect(info.color).toBe('#ef4444')
  })

  it('1.0 → red', () => {
    expect(deepfakeLabel(1.0).label).toBe('Likely synthetic')
  })

  it('clamps values > 1.0', () => {
    expect(deepfakeLabel(1.5).label).toBe('Likely synthetic')
  })

  it('clamps values < 0.0', () => {
    expect(deepfakeLabel(-0.5).label).toBe('Likely authentic')
  })
})

// ── resolveTimeRange ────────────────────────────────────────────────────

describe('resolveTimeRange', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    vi.setSystemTime(new Date('2026-05-09T14:30:00Z'))
  })

  afterEach(() => {
    vi.useRealTimers()
  })

  it('today → since is start of UTC day', () => {
    const { since, until } = resolveTimeRange('today', '', '')
    expect(since).toBe('2026-05-09T00:00:00.000Z')
    expect(until).toBe('2026-05-09T14:30:00.000Z')
  })

  it('7d → since is 7 days ago', () => {
    const { since } = resolveTimeRange('7d', '', '')
    expect(since).toBe('2026-05-02T14:30:00.000Z')
  })

  it('30d → since is 30 days ago', () => {
    const { since } = resolveTimeRange('30d', '', '')
    expect(since).toBe('2026-04-09T14:30:00.000Z')
  })

  it('custom → adds T00:00:00Z to from and T23:59:59Z to to', () => {
    const { since, until } = resolveTimeRange('custom', '2026-05-01', '2026-05-08')
    expect(since).toBe('2026-05-01T00:00:00.000Z')
    expect(until).toBe('2026-05-08T23:59:59.000Z')
  })

  it('custom with empty from → since is empty string', () => {
    const { since } = resolveTimeRange('custom', '', '2026-05-08')
    expect(since).toBe('')
  })

  it('custom with empty to → until falls back to now', () => {
    const { until } = resolveTimeRange('custom', '2026-05-01', '')
    expect(until).toBe('2026-05-09T14:30:00.000Z')
  })

  it('BUG R8: "today" uses UTC boundaries, not local time', () => {
    // An analyst in UTC+5:30 selecting "Today" at 2:00 AM local gets
    // UTC start of day (previous day 18:30 local). Documenting the behavior.
    const { since } = resolveTimeRange('today', '', '')
    expect(since).toContain('T00:00:00') // UTC midnight, not local midnight
  })
})

// ── compareByUrgency ────────────────────────────────────────────────────

describe('compareByUrgency', () => {
  it('sorts by signal count descending', () => {
    const a = makeTopic({ signal_count: 5 })
    const b = makeTopic({ signal_count: 2 })
    expect(compareByUrgency(a, b)).toBeLessThan(0) // a first
    expect(compareByUrgency(b, a)).toBeGreaterThan(0)
  })

  it('equal signals → sorts by last_activity descending', () => {
    const a = makeTopic({ signal_count: 3, last_activity: '2026-07-27T10:00:00Z' })
    const b = makeTopic({ signal_count: 3, last_activity: '2026-07-27T08:00:00Z' })
    expect(compareByUrgency(a, b)).toBeLessThan(0) // a more recent, comes first
  })

  it('null last_activity treated as oldest', () => {
    const a = makeTopic({ signal_count: 0, last_activity: null })
    const b = makeTopic({ signal_count: 0, last_activity: '2026-07-27T08:00:00Z' })
    expect(compareByUrgency(a, b)).toBeGreaterThan(0) // b first
  })

  it('both null last_activity → equal', () => {
    const a = makeTopic({ signal_count: 0, last_activity: null })
    const b = makeTopic({ signal_count: 0, last_activity: null })
    expect(compareByUrgency(a, b)).toBe(0)
  })

  it('undefined signal_count treated as zero', () => {
    const a = makeTopic({ signal_count: undefined, last_activity: '2026-07-27T10:00:00Z' })
    const b = makeTopic({ signal_count: 1, last_activity: '2026-07-27T08:00:00Z' })
    expect(compareByUrgency(a, b)).toBeGreaterThan(0) // b has signal, comes first
  })
})

// ── resolveWorkspaceView ────────────────────────────────────────────────

describe('resolveWorkspaceView', () => {
  it('base path → intelligence', () => {
    expect(resolveWorkspaceView('/topics/t1', 't1')).toBe('intelligence')
  })

  it('/content → content', () => {
    expect(resolveWorkspaceView('/topics/t1/content', 't1')).toBe('content')
  })

  it('/map → map', () => {
    expect(resolveWorkspaceView('/topics/t1/map', 't1')).toBe('map')
  })

  it('/feed → content (backward compat)', () => {
    expect(resolveWorkspaceView('/topics/t1/feed', 't1')).toBe('content')
  })

  it('unknown suffix → intelligence', () => {
    expect(resolveWorkspaceView('/topics/t1/unknown', 't1')).toBe('intelligence')
  })
})

// ── feedTimestamp ───────────────────────────────────────────────────────

describe('feedTimestamp', () => {
  // Issue #49: the feed filters on publication time, so the card must show the
  // timestamp the filter acted on rather than when the scraper ran.
  it('prefers publication time', () => {
    const item = makeContentItem({
      captured_at: '2026-09-01T12:00:00Z',
      published_at: '2026-03-04T09:00:00Z',
    })
    expect(feedTimestamp(item)).toEqual({ iso: '2026-03-04T09:00:00Z', label: 'Published' })
  })

  it('falls back to capture time when publication time is unknown', () => {
    const item = makeContentItem({ captured_at: '2026-09-01T12:00:00Z', published_at: null })
    expect(feedTimestamp(item)).toEqual({ iso: '2026-09-01T12:00:00Z', label: 'Collected' })
  })

  it('treats a missing field as unknown', () => {
    const item = makeContentItem({ captured_at: '2026-09-01T12:00:00Z' })
    delete (item as { published_at?: string | null }).published_at
    expect(feedTimestamp(item).label).toBe('Collected')
  })
})

// ── applyClientFilters ──────────────────────────────────────────────────

describe('applyClientFilters', () => {
  const items = [
    makeContentItem({ language: 'en', credibility_score_at_capture: 80, captured_at: '2026-05-05T10:00:00Z' }),
    makeContentItem({ language: 'hi', credibility_score_at_capture: 50, captured_at: '2026-05-06T10:00:00Z' }),
    makeContentItem({ language: 'en', credibility_score_at_capture: 30, captured_at: '2026-05-07T10:00:00Z' }),
  ]

  it('filters by language', () => {
    const result = applyClientFilters(items, { language: 'hi' })
    expect(result).toHaveLength(1)
    expect(result[0].language).toBe('hi')
  })

  it('filters by credibility_min', () => {
    const result = applyClientFilters(items, { credibility_min: 50 })
    expect(result).toHaveLength(2)
  })

  // Issue #49: date bounds run server side on publication time. A second pass
  // here would narrow the loaded page against capture time, which is the bug.
  it('leaves date_from to the server', () => {
    const result = applyClientFilters(items, { date_from: '2026-05-06T00:00:00Z' })
    expect(result).toHaveLength(3)
  })

  it('leaves date_to to the server', () => {
    const result = applyClientFilters(items, { date_to: '2026-05-06T12:00:00Z' })
    expect(result).toHaveLength(3)
  })

  it('null/undefined filter values pass through', () => {
    const result = applyClientFilters(items, {})
    expect(result).toHaveLength(3)
  })

  it('empty items returns empty', () => {
    const result = applyClientFilters([], { language: 'en' })
    expect(result).toHaveLength(0)
  })

  it('multiple filters compose as AND', () => {
    const result = applyClientFilters(items, { language: 'en', credibility_min: 50 })
    expect(result).toHaveLength(1)
    expect(result[0].credibility_score_at_capture).toBe(80)
  })
})

// ── contentDisplayText ──────────────────────────────────────────────────

describe('contentDisplayText (issue #77)', () => {
  it('leads with the title and keeps the text as the excerpt', () => {
    const item = makeContentItem({ title: 'Headline', clean_text: 'Body' })
    expect(contentDisplayText(item)).toEqual({ headline: 'Headline', excerpt: 'Body', hasText: true })
  })

  it('falls back to the text when the source gave no title', () => {
    const item = makeContentItem({ title: null, clean_text: 'Body only' })
    expect(contentDisplayText(item)).toEqual({ headline: 'Body only', excerpt: null, hasText: true })
  })

  it('prefers the translation over the original text', () => {
    const item = makeContentItem({ title: null, clean_text: 'मूल पाठ', translated_text: 'Translated' })
    expect(contentDisplayText(item).headline).toBe('Translated')
  })

  it('treats a blank title or translation as missing', () => {
    const item = makeContentItem({ title: '   ', clean_text: 'Body', translated_text: '' })
    expect(contentDisplayText(item)).toEqual({ headline: 'Body', excerpt: null, hasText: true })
  })

  it('says no text was extracted rather than rendering an empty headline', () => {
    const item = makeContentItem({ title: null, clean_text: '  \n ' })
    expect(contentDisplayText(item)).toEqual({ headline: NO_TEXT_EXTRACTED, excerpt: null, hasText: false })
  })
})

// ── fillTimelineGaps (issue #79) ────────────────────────────────────────

describe('fillTimelineGaps (issue #79)', () => {
  function bucket(at: string, overrides: Partial<TimelineBucket> = {}): TimelineBucket {
    return {
      bucket: at,
      supporting: 3,
      opposing: 2,
      neutral: 1,
      unsupported_language: 0,
      unscored: 4,
      total: 10,
      mean_hostility: 0.4,
      hostility_sample_count: 6,
      ...overrides,
    }
  }

  const NOW = new Date('2026-09-12T15:30:00Z')

  it('inserts an empty bucket for every day with no data', () => {
    const filled = fillTimelineGaps(
      [bucket('2026-09-08T00:00:00Z'), bucket('2026-09-12T00:00:00Z')],
      'day',
      { days: 4, now: NOW },
    )
    expect(filled.map((b) => b.bucket.slice(0, 10))).toEqual([
      '2026-09-08',
      '2026-09-09',
      '2026-09-10',
      '2026-09-11',
      '2026-09-12',
    ])
  })

  it('keeps the real buckets untouched', () => {
    const real = bucket('2026-09-08T00:00:00Z', { supporting: 12 })
    const filled = fillTimelineGaps([real], 'day', { days: 4, now: NOW })
    expect(filled[0]).toBe(real)
  })

  // An empty bucket is no volume and no hostility observed. A hostility of
  // 0.0 would draw calm that nobody measured.
  it('fills with zero volume and no hostility', () => {
    const filled = fillTimelineGaps([bucket('2026-09-12T00:00:00Z')], 'day', {
      days: 1,
      now: NOW,
    })
    expect(filled[0]).toEqual({
      bucket: '2026-09-11T00:00:00Z',
      supporting: 0,
      opposing: 0,
      neutral: 0,
      unsupported_language: 0,
      unscored: 0,
      total: 0,
      mean_hostility: null,
      hostility_sample_count: 0,
    })
  })

  // The case from the issue: five weeks between 07-30 and 09-08 vanished.
  it('restores a multi-week gap at its true width', () => {
    const filled = fillTimelineGaps(
      [bucket('2026-07-30T00:00:00Z'), bucket('2026-09-08T00:00:00Z')],
      'day',
      { days: 90, now: NOW },
    )
    const keys = filled.map((b) => b.bucket.slice(0, 10))
    expect(keys.indexOf('2026-09-08') - keys.indexOf('2026-07-30')).toBe(40)
  })

  it('spans the whole requested range, not only the data', () => {
    const filled = fillTimelineGaps([bucket('2026-09-10T00:00:00Z')], 'day', {
      days: 14,
      now: NOW,
    })
    expect(filled[0].bucket.slice(0, 10)).toBe('2026-08-29')
    expect(filled.at(-1)?.bucket.slice(0, 10)).toBe('2026-09-12')
    expect(filled).toHaveLength(15)
  })

  // Postgres DATE_TRUNC('week') starts weeks on Monday.
  it('steps weekly buckets a week at a time from Monday', () => {
    const filled = fillTimelineGaps(
      [bucket('2026-08-03T00:00:00Z'), bucket('2026-08-24T00:00:00Z')],
      'week',
      { days: 30, now: NOW },
    )
    expect(filled.map((b) => b.bucket.slice(0, 10))).toEqual([
      '2026-08-03',
      '2026-08-10',
      '2026-08-17',
      '2026-08-24',
      '2026-08-31',
      '2026-09-07',
    ])
  })

  it('keeps a bucket that falls outside the computed window', () => {
    const filled = fillTimelineGaps([bucket('2026-09-13T00:00:00Z')], 'day', {
      days: 1,
      now: NOW,
    })
    expect(filled.map((b) => b.bucket.slice(0, 10))).toEqual([
      '2026-09-11',
      '2026-09-12',
      '2026-09-13',
    ])
  })

  it('returns nothing when there is no data, so the empty state still shows', () => {
    expect(fillTimelineGaps([], 'day', { days: 90, now: NOW })).toEqual([])
  })
})

describe('isIsolatedReading (issue #79)', () => {
  function withHostility(values: (number | null)[]): TimelineBucket[] {
    return values.map((mean_hostility, i) => ({
      bucket: `2026-09-${String(i + 1).padStart(2, '0')}T00:00:00Z`,
      supporting: 0,
      opposing: 0,
      neutral: 0,
      unsupported_language: 0,
      unscored: 0,
      total: 0,
      mean_hostility,
      hostility_sample_count: mean_hostility == null ? 0 : 1,
    }))
  }

  it('is true for a reading with no reading either side', () => {
    expect(isIsolatedReading(withHostility([null, 0.4, null]), 1)).toBe(true)
  })

  it('is true at either end of the series', () => {
    const buckets = withHostility([0.4, null, 0.2])
    expect(isIsolatedReading(buckets, 0)).toBe(true)
    expect(isIsolatedReading(buckets, 2)).toBe(true)
  })

  it('is false for a reading the line already joins to a neighbour', () => {
    const buckets = withHostility([0.4, 0.5, null])
    expect(isIsolatedReading(buckets, 0)).toBe(false)
    expect(isIsolatedReading(buckets, 1)).toBe(false)
  })

  // 0.0 is a real reading of no hostility, not a missing one.
  it('treats a reading of 0.0 as a reading', () => {
    expect(isIsolatedReading(withHostility([0, 0.3]), 1)).toBe(false)
  })

  it('is false for a bucket with no reading', () => {
    expect(isIsolatedReading(withHostility([null, null]), 0)).toBe(false)
  })
})

describe('qualityGateLabel', () => {
  it('names every gate the classifier and the scripts write', () => {
    expect(qualityGateLabel('too_short')).toBe('too short')
    expect(qualityGateLabel('paywall')).toBe('paywall')
    expect(qualityGateLabel('nav_icon')).toBe('menu icons')
    expect(qualityGateLabel('unique_ratio')).toBe('repeated words')
    expect(qualityGateLabel('punctuation')).toBe('link list')
    expect(qualityGateLabel('ratio')).toBe('mostly page layout')
    expect(qualityGateLabel('unfetchable')).toBe('page gone')
    expect(qualityGateLabel('duplicate')).toBe('duplicate')
    expect(qualityGateLabel('legacy')).toBe('older rules')
  })

  it('shows an unknown gate as written rather than hiding it', () => {
    expect(qualityGateLabel('page_clutter')).toBe('page clutter')
    expect(qualityGateLabel(null)).toBe('unknown reason')
  })
})
