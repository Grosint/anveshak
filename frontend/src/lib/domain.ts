/**
 * Extracted business logic — imported by both components and tests.
 *
 * Every function here was previously inline inside a React component.
 * Moving them here eliminates the #1 testing problem: tests re-implementing
 * logic that drifts from the real code.
 */
import type { Signal } from '../api/signals'
import type { ContentItem, ContentFilters } from '../api/content'
import type { Topic } from '../api/topics'
import type { TimelineBucket, TimelineBucketUnit } from '../api/timeline'

// ── Actor View ──────────────────────────────────────────────────────────

/**
 * Identifier types that name an account rather than a value.
 *
 * Only these open an Actor View, because a phone number or a UPI ID has no
 * authored content to aggregate.
 */
const HANDLE_IDENTIFIER_TYPES = new Set([
  'telegram_handle',
  'instagram_handle',
  'twitter_handle',
  'social_handle',
])

export function isHandleIdentifier(entityType: string): boolean {
  return HANDLE_IDENTIFIER_TYPES.has(entityType.toLowerCase())
}

// ── Signal severity ───────────────────────────────────────────────────────────────

/**
 * The fields every severity and title helper reads.
 *
 * Endpoints that select `signals.*` return the stored columns without the
 * joined counts, so those two fields are optional and fall back to
 * `evidence`. A full `Signal` satisfies this shape.
 */
export interface SignalLike {
  signal_type: string
  evidence: unknown
  independent_source_count?: number | null
  cluster_item_count?: number | null
}

/**
 * Independent source count, from the joined column or from `evidence`.
 *
 * Returns null when neither carries it, so a call site can tell "not
 * measured" apart from "measured zero".
 */
export function independentSourceCount(signal: SignalLike): number | null {
  if (typeof signal.independent_source_count === 'number') {
    return signal.independent_source_count
  }
  const evidence = (signal.evidence ?? {}) as Record<string, unknown>
  const fromEvidence = evidence.independent_source_count
  return typeof fromEvidence === 'number' ? fromEvidence : null
}

export function inferSeverity(signal: Signal): string {
  const isc = signal.independent_source_count ?? 0
  if (isc >= 3) return 'HIGH'
  if (isc >= 2) return 'MEDIUM'
  const t = signal.signal_type.toUpperCase()
  // Engine C signal types
  if (t.includes('IDENTIFIER_CONVERGENCE')) return 'HIGH'
  if (t.includes('SCAM_TEMPLATE_MATCH')) return 'MEDIUM'
  if (t.includes('MULTI_SOURCE_CONVERGENCE')) return 'HIGH'
  if (t.includes('HIGH') || t.includes('CRITICAL')) return 'HIGH'
  if (t.includes('MED')) return 'MEDIUM'
  if (t.includes('LOW')) return 'LOW'
  return 'LOW'
}

export type SeverityLevel = 'HIGH' | 'MEDIUM' | 'LOW'

export function inferSeverityFromISC(isc: number): SeverityLevel {
  if (isc >= 3) return 'HIGH'
  if (isc >= 2) return 'MEDIUM'
  return 'LOW'
}

/**
 * Severity is a magnitude, not an alarm. See ADR 0001.
 *
 * It is computed from propagation facts rather than from content, so the
 * definition is sound. A red badge on a narrative about a political group
 * reads as a verdict, and this system does not issue verdicts, so no level
 * renders in the danger colour. The three levels differ in weight, not in
 * temperature.
 */
export const SEVERITY_VARIANT: Record<string, 'danger' | 'warning' | 'success' | 'default' | 'accent' | 'ghost'> = {
  HIGH: 'accent', MEDIUM: 'default', LOW: 'ghost',
}

// ── Severity as an auditable measurement ────────────────────────────────

export interface SeverityMeasurement {
  level: SeverityLevel
  /** What was counted. */
  value: number
  /** The threshold this measurement crossed. */
  threshold: number
  /** The arithmetic, written out for the analyst to check. */
  statement: string
}

/**
 * The arithmetic behind a severity badge.
 *
 * An analyst sees why rather than only how loud, and can recompute it from
 * rows in the database.
 */
/**
 * An identifier signal has no narrative cluster and no independent source
 * count. It is measured by the sources carrying the identifier, against the
 * topic's identifier threshold when the evidence records it.
 */
function identifierMeasurement(signal: Signal): SeverityMeasurement {
  const evidence = (signal.evidence ?? {}) as Record<string, unknown>
  const count = typeof evidence.source_count === 'number' ? evidence.source_count : 0
  const recorded = evidence.identifier_signal_threshold
  const threshold = typeof recorded === 'number' ? recorded : null
  return {
    level: inferSeverityFromISC(count),
    value: count,
    threshold: threshold ?? 0,
    statement: threshold === null
      ? `${count} sources carry the identifier`
      : `${count} of ${threshold} sources, threshold ${threshold}`,
  }
}

export function severityMeasurement(signal: Signal): SeverityMeasurement {
  if (signal.signal_type === 'identifier_convergence') return identifierMeasurement(signal)
  const isc = signal.independent_source_count ?? 0
  const level = inferSeverityFromISC(isc)
  const threshold = level === 'HIGH' ? 3 : 2
  return {
    level,
    value: isc,
    threshold,
    statement: `${isc} of ${threshold} independent sources, threshold ${threshold}`,
  }
}

// ── Signal titles ───────────────────────────────────────────────────────

// ── People ──────────────────────────────────────────────────────────────

/**
 * How a person the API names by id is shown.
 *
 * The username when the API resolved one. An id with no user behind it, such
 * as a deleted account, reads as unknown: a raw id means nothing to an analyst.
 */
export function personLabel(name: string | null | undefined): string {
  return name || 'Unknown user'
}

/**
 * Shorten a source name for display.
 *
 * Only a URL is reduced to its host. A handle such as "r/india" is left
 * alone: splitting it on "/" left the chip reading "r", which is evidence
 * the analyst cannot check.
 */
export function displaySourceName(name: string): string {
  if (!/^https?:\/\//i.test(name)) return name
  return name.replace(/^https?:\/\/(www\.)?/i, '').split('/')[0]
}

/**
 * A title states what was measured, never what it means. See ADR 0001.
 *
 * No title asserts that a narrative is false, that content is dangerous, or
 * that an event will occur. Wording that survives scrutiny is wording an
 * analyst can check against the evidence on the card.
 */
export function signalTitle(signal: SignalLike): string {
  const evidence = (signal.evidence ?? {}) as Record<string, unknown>
  const num = (key: string): number | null => {
    const value = evidence[key]
    return typeof value === 'number' ? value : null
  }
  const isc = signal.independent_source_count ?? num('independent_source_count') ?? 0

  switch (signal.signal_type) {
    case 'multi_source_convergence':
    case 'threshold_crossed':
      return `${isc} independent sources carrying one narrative`

    case 'cross_topic_convergence':
      return 'Narrative matched across two topics'

    case 'new_cluster':
      return `New cluster of ${signal.cluster_item_count ?? 0} items`

    case 'hostility_shift': {
      const drop = num('drop')
      const hours = num('window_hours')
      const delta = drop === null ? '' : ` by ${Math.abs(drop).toFixed(2)}`
      const window = hours === null ? '' : ` over ${hours}h`
      return `Mean hostility changed${delta}${window}`
    }

    // Kept for signals stored before the #30 rebase. Nothing fires it now.
    case 'sentiment_shift': {
      const drop = num('drop')
      const hours = num('window_hours')
      const delta = drop === null ? '' : ` by ${Math.abs(drop).toFixed(2)}`
      const window = hours === null ? '' : ` over ${hours}h`
      return `Mean sentiment changed${delta}${window}`
    }

    case 'manufactured_narrative': {
      const items = num('item_count')
      const accounts = num('account_count')
      const counts = items !== null && accounts !== null
        ? `${items} items from ${accounts} accounts`
        : 'Item and account counts rose'
      return `${counts}, independent sources flat at ${num('independent_source_count') ?? isc}`
    }

    case 'mobilization_call': {
      const items = num('item_count')
      const count = items === null ? '' : ` in ${items} posts`
      return `Public call to assemble found${count}`
    }

    case 'identifier_convergence': {
      const sources = num('source_count')
      return sources === null
        ? 'Identifier seen across independent sources'
        : `Identifier seen in ${sources} sources`
    }

    case 'scam_template_match':
      return `Content matched a known template in ${num('match_count') ?? 1} items`

    default:
      return signal.signal_type.replace(/_/g, ' ')
  }
}

// ── Confidence badge ────────────────────────────────────────────────────

export function confidenceVariant(score: number): 'success' | 'warning' | 'danger' {
  const pct = Math.round(score * 100)
  if (pct >= 70) return 'success'
  if (pct >= 40) return 'warning'
  return 'danger'
}

// ── Credibility label ───────────────────────────────────────────────────

export interface CredibilityInfo {
  label: string
  color: string
}

export function credibilityLabel(score: number): CredibilityInfo {
  if (score >= 70) return { label: 'High', color: 'bg-cred-high/20 text-cred-high' }
  if (score >= 40) return { label: 'Medium', color: 'bg-cred-mid/20 text-cred-mid' }
  return { label: 'Low', color: 'bg-cred-low/20 text-cred-low' }
}

// ── Deepfake meter ──────────────────────────────────────────────────────

export type DeepfakeLevel = 'authentic' | 'inconclusive' | 'synthetic'

export interface DeepfakeInfo {
  level: DeepfakeLevel
  label: string
  color: string
  cssClass: string
}

/**
 * Score at which a cluster or item is flagged as "Likely synthetic". The flag
 * states a likelihood, never a verdict (architectural rule 7), so every surface
 * that shows it renders the same `deepfakeLabel` wording from this one cut-off.
 */
export const SYNTHETIC_FLAG_THRESHOLD = 0.7

export function isLikelySynthetic(score: number | null | undefined): score is number {
  return score != null && score >= SYNTHETIC_FLAG_THRESHOLD
}

export function deepfakeLabel(score: number): DeepfakeInfo {
  const pct = Math.max(0, Math.min(1, score))
  if (pct < 0.3)
    return { level: 'authentic', label: 'Likely authentic', color: '#10b981', cssClass: 'text-cred-high' }
  if (pct < SYNTHETIC_FLAG_THRESHOLD)
    return { level: 'inconclusive', label: 'Inconclusive', color: '#f59e0b', cssClass: 'text-signal-med' }
  return { level: 'synthetic', label: 'Likely synthetic', color: '#ef4444', cssClass: 'text-signal-high' }
}

// ── Time range resolution ───────────────────────────────────────────────

export type TimePreset = 'today' | '7d' | '14d' | '30d' | 'day' | 'custom'

export function resolveTimeRange(
  preset: TimePreset,
  customFrom: string,
  customTo: string,
): { since: string; until: string } {
  const now = new Date()
  const until = now.toISOString()

  if (preset === 'today') {
    const startOfDay = new Date(now)
    startOfDay.setUTCHours(0, 0, 0, 0)
    return { since: startOfDay.toISOString(), until }
  }
  if (preset === 'day') {
    // Single day mode — customFrom holds the YYYY-MM-DD
    if (!customFrom) return resolveTimeRange('today', '', '')
    const dayStart = new Date(customFrom + 'T00:00:00Z')
    const dayEnd = new Date(customFrom + 'T23:59:59Z')
    return { since: dayStart.toISOString(), until: dayEnd.toISOString() }
  }
  if (preset === '7d') {
    const d = new Date(now)
    d.setUTCDate(d.getUTCDate() - 7)
    return { since: d.toISOString(), until }
  }
  if (preset === '14d') {
    const d = new Date(now)
    d.setUTCDate(d.getUTCDate() - 14)
    return { since: d.toISOString(), until }
  }
  if (preset === '30d') {
    const d = new Date(now)
    d.setUTCDate(d.getUTCDate() - 30)
    return { since: d.toISOString(), until }
  }
  const since = customFrom ? new Date(customFrom + 'T00:00:00Z').toISOString() : ''
  const customUntil = customTo
    ? new Date(customTo + 'T23:59:59Z').toISOString()
    : until
  return { since, until: customUntil }
}

// ── Sentiment Timeline ──────────────────────────────────────────────────

const DAY_MS = 24 * 60 * 60 * 1000

// Mirrors Postgres DATE_TRUNC in UTC: midnight for a day, Monday midnight
// for a week.
function truncateBucket(time: number, unit: TimelineBucketUnit): number {
  const midnight = Math.floor(time / DAY_MS) * DAY_MS
  if (unit === 'day') return midnight
  const daysSinceMonday = (new Date(midnight).getUTCDay() + 6) % 7
  return midnight - daysSinceMonday * DAY_MS
}

function emptyBucket(time: number): TimelineBucket {
  return {
    bucket: new Date(time).toISOString().replace('.000Z', 'Z'),
    supporting: 0,
    opposing: 0,
    neutral: 0,
    unsupported_language: 0,
    unscored: 0,
    total: 0,
    // No hostility was observed. 0.0 would draw calm that nobody measured.
    mean_hostility: null,
    hostility_sample_count: 0,
  }
}

/**
 * One bucket per day or week across the requested range, issue #79.
 *
 * The API returns only buckets that hold content, and the chart's x-axis is
 * categorical, so a missing day took no space: five silent weeks collapsed
 * and the dates either side sat together as neighbours. Filling every
 * bucket makes spacing proportional to time, so a gap shows at its true
 * width. The range runs from `days` before `now` to `now`, widened to cover
 * any bucket outside it so no data is dropped.
 *
 * No data returns no buckets, so the caller's empty state still applies.
 */
export function fillTimelineGaps(
  buckets: TimelineBucket[],
  unit: TimelineBucketUnit,
  window: { days: number; now: Date },
): TimelineBucket[] {
  if (buckets.length === 0) return []

  const byTime = new Map<number, TimelineBucket>()
  for (const bucket of buckets) {
    byTime.set(truncateBucket(Date.parse(bucket.bucket), unit), bucket)
  }

  const step = unit === 'day' ? DAY_MS : 7 * DAY_MS
  const now = window.now.getTime()
  const times = [...byTime.keys()]
  const start = Math.min(truncateBucket(now - window.days * DAY_MS, unit), ...times)
  const end = Math.max(truncateBucket(now, unit), ...times)

  const filled: TimelineBucket[] = []
  for (let time = start; time <= end; time += step) {
    filled.push(byTime.get(time) ?? emptyBucket(time))
  }
  return filled
}

/**
 * A hostility reading with no reading on either side, issue #79.
 *
 * The hostility line breaks wherever a bucket has none, because a line drawn
 * across a gap invents values nobody observed. A reading with no neighbour
 * then has no line segment at all, so the chart marks it with a dot or it
 * would vanish.
 */
export function isIsolatedReading(buckets: TimelineBucket[], index: number): boolean {
  const hasReading = (i: number) => buckets[i]?.mean_hostility != null
  return hasReading(index) && !hasReading(index - 1) && !hasReading(index + 1)
}

// ── Source health ───────────────────────────────────────────────────────

export type HealthStatus = 'healthy' | 'degraded' | 'down'

/**
 * Platforms the API can probe on demand. Every other source's health comes
 * from its collection: dark web through the scraper's Tor proxy, social
 * accounts through their adapters. The API refuses a re-check for those.
 */
const PROBEABLE_PLATFORMS = new Set(['rss', 'web'])

export function canRecheckHealth(platform: string): boolean {
  return PROBEABLE_PLATFORMS.has(platform)
}

// ── Topic urgency sort ─────────────────────────────────────────────────

export function compareByUrgency(a: Topic, b: Topic): number {
  const aSig = a.signal_count ?? 0
  const bSig = b.signal_count ?? 0
  if (aSig !== bSig) return bSig - aSig
  const aTime = a.last_activity ? new Date(a.last_activity).getTime() : 0
  const bTime = b.last_activity ? new Date(b.last_activity).getTime() : 0
  return bTime - aTime
}

// ── Workspace view resolution ──────────────────────────────────────────

export type WorkspaceView = 'intelligence' | 'content' | 'map'

export const WORKSPACE_VIEWS: { key: WorkspaceView; label: string; path: string }[] = [
  { key: 'intelligence', label: 'Intelligence', path: '' },
  { key: 'content', label: 'Content', path: '/content' },
  { key: 'map', label: 'Map', path: '/map' },
]

export function resolveWorkspaceView(pathname: string, topicId: string): WorkspaceView {
  const base = `/topics/${topicId}`
  const match = WORKSPACE_VIEWS.find((v) => v.path && pathname === `${base}${v.path}`)
  if (match) return match.key
  // Backward compat: /feed → content
  if (pathname === `${base}/feed`) return 'content'
  return 'intelligence'
}

// ── Client-side content filtering ───────────────────────────────────────

/**
 * The timestamp a content card should lead with.
 *
 * The feed filters on publication time and falls back to capture time, so the
 * card shows the same thing. Labelling which one it is keeps "6 months ago" on
 * a backfilled item from reading as a stale feed.
 */
export function feedTimestamp(
  item: Pick<ContentItem, 'captured_at'> & { published_at?: string | null },
): { iso: string; label: 'Published' | 'Collected' } {
  return item.published_at
    ? { iso: item.published_at, label: 'Published' }
    : { iso: item.captured_at, label: 'Collected' }
}

export const NO_TEXT_EXTRACTED = 'No text extracted'

/**
 * What a content card shows as its headline and excerpt.
 *
 * Most RSS and social items carry no title, only text, so a card that renders
 * the title alone shows an empty body. The headline falls back to the text,
 * translation first, and says so explicitly when there is no text at all.
 * Blank strings count as missing.
 */
export interface ContentDisplayText {
  headline: string
  excerpt: string | null
  hasText: boolean
}

export function contentDisplayText(
  item: Pick<ContentItem, 'title' | 'clean_text' | 'translated_text'>,
): ContentDisplayText {
  const title = item.title?.trim() || null
  const text = item.translated_text?.trim() || item.clean_text?.trim() || null
  if (title) return { headline: title, excerpt: text, hasText: true }
  if (text) return { headline: text, excerpt: null, hasText: true }
  return { headline: NO_TEXT_EXTRACTED, excerpt: null, hasText: false }
}

/**
 * Why a hidden item is hidden, in the words an analyst would use.
 *
 * Gates come from anveshak.quality.classify and from the scripts that set an
 * override verdict. A gate added there and not here is shown as written, so a
 * new rule is visible before it has a label rather than hidden behind one.
 */
const QUALITY_GATE_LABELS: Record<string, string> = {
  too_short: 'too short',
  paywall: 'paywall',
  nav_icon: 'menu icons',
  unique_ratio: 'repeated words',
  punctuation: 'link list',
  ratio: 'mostly page layout',
  unfetchable: 'page gone',
  duplicate: 'duplicate',
  legacy: 'older rules',
}

export function qualityGateLabel(gate: string | null | undefined): string {
  if (!gate) return 'unknown reason'
  return QUALITY_GATE_LABELS[gate] ?? gate.replace(/_/g, ' ')
}

export function applyClientFilters(items: ContentItem[], filters: ContentFilters): ContentItem[] {
  return items.filter((item) => {
    if (filters.language && item.language !== filters.language) return false
    if (filters.credibility_min !== undefined && item.credibility_score_at_capture < filters.credibility_min) return false
    // Date bounds are not here on purpose: they run server side on publication
    // time, so a client pass over the loaded page would narrow the feed twice
    // and would compare against the wrong timestamp.
    return true
  })
}
