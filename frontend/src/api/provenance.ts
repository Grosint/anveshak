import api from './client'
import type { ContentItem } from './content'
import type { AuditEntry, Source } from './sources'
import type { PaginatedResponse } from './types'

// ── Identifier Provenance ──────────────────────────────────────────────

export interface IdentifierContentItem {
  id: string
  title: string | null
  snippet: string
  captured_at: string
  platform: string | null
}

export interface IdentifierSource {
  id: string
  name: string
  platform: string
  credibility_score: number
}

export interface IdentifierCluster {
  id: string
  label: string | null
  isc: number
  item_count: number
}

export interface IdentifierSignal {
  id: string
  status: string
  fired_at: string
}

export interface CrossTopicAppearance {
  topic_name: string
  mention_count: number
}

export interface IdentifierProvenance {
  identifier_value: string
  topic_id: string
  content_items: IdentifierContentItem[]
  sources: IdentifierSource[]
  clusters: IdentifierCluster[]
  signals: IdentifierSignal[]
  cross_topic_appearances: CrossTopicAppearance[]
}

// ── Content Provenance ─────────────────────────────────────────────────

export interface ContentProvenance {
  id: string
  url: string | null
  clean_text: string
  translated_text: string | null
  language: string
  captured_at: string
  content_hash: string
  credibility_score_at_capture: number
  topic_id: string
  narrative_cluster_id: string | null
  source: {
    id: string | null
    name: string | null
    platform: string | null
    credibility_score: number | null
  }
  cluster: {
    label: string | null
    isc: number | null
  } | null
  identifiers: Array<{
    entity_type: string
    entity_text: string
    confidence: number
  }>
  vision_results: Array<{
    deepfake_score: number | null
    deepfake_model: string | null
    yolo_detections: Array<{ label?: string; class?: string; confidence: number }> | null
    clip_labels: Array<{ label: string; score: number }> | null
    synthetic_probability: number | null
    processed_at: string | null
    storage_path: string | null
    asset_type: string | null
    exif_data: Record<string, unknown> | null
    phash: string | null
  }>
}

// ── Source Provenance (composed from existing endpoints) ────────────────

export interface SourceProvenance {
  id: string
  name: string
  platform: string
  credibility_score: number
  health_status: string
  recent_content: Array<{
    id: string
    title: string | null
    captured_at: string
  }>
  topic_links: string[]
  audit_log: Array<{
    id: string
    old_score: number
    new_score: number
    reason: string
    created_at: string
  }>
}

// ── Cluster Provenance ─────────────────────────────────────────────────

export interface ClusterSourceSpread {
  source_id: string
  source_name: string
  platform: string
  first_seen: string
  last_seen: string
  item_count: number
}

export interface ClusterProvenance {
  id: string
  label: string | null
  item_count: number
  isc: number
  executive_summary: string | null
  created_at: string | null
  growth_24h: number
  /** Highest deepfake probability across every item in the cluster, not only `items`. */
  max_deepfake_score: number | null
  items: Array<{
    id: string
    title: string | null
    clean_text: string
    captured_at: string
    platform: string | null
    source_name: string | null
    source_id: string | null
    deepfake_score: number | null
  }>
  identifiers: Array<{
    entity_type: string
    entity_text: string
    mention_count: number
    source_count: number
  }>
  signal: {
    id: string
    status: string
    fired_at: string
    signal_type: string
    description: string
    threshold_crossed_at: string
  } | null
  source_spread: ClusterSourceSpread[]
  linked_tracker: {
    id: string
    case_number: string
    title: string
    status: 'watching' | 'active' | 'concluded'
  } | null
}

// ── Cluster Flow Graph ────────────────────────────────────────────────

export interface FlowNode {
  id: string
  name: string
  platform: string
  first_seen: string
  item_count: number
}

export interface FlowEdge {
  source: string
  target: string
  edge_type: 'temporal' | 'shared_identifier'
  time_delta_hours?: number
  shared_count?: number
}

export interface ClusterFlow {
  cluster_id: string
  nodes: FlowNode[]
  temporal_edges: FlowEdge[]
  shared_identifier_edges: FlowEdge[]
}

// ── API Functions ──────────────────────────────────────────────────────

export const provenanceApi = {
  identifierProvenance: (identifierValue: string, topicId: string) =>
    api
      .get<IdentifierProvenance>(
        `/api/v1/identifiers/${encodeURIComponent(identifierValue)}/provenance`,
        { params: { topic_id: topicId } },
      )
      .then((r) => r.data),

  contentProvenance: (contentId: string) =>
    api
      .get<ContentProvenance>(`/api/v1/content/${contentId}/provenance`)
      .then((r) => r.data),

  // Source provenance: composed from existing endpoints
  sourceProvenance: async (sourceId: string, topicId: string): Promise<SourceProvenance> => {
    const [sourceRes, auditRes, contentRes] = await Promise.all([
      api.get<PaginatedResponse<Source>>(`/api/v1/sources`, {
        params: { offset: 0, limit: 200 },
      }),
      api.get<AuditEntry[]>(`/api/v1/sources/${sourceId}/audit-log`),
      api.get<ContentItem[]>(`/api/v1/topics/${topicId}/content`, {
        params: { source_id: sourceId, limit: 5, sort_by: 'captured_at' },
      }),
    ])
    const source = sourceRes.data.items.find((s) => s.id === sourceId)

    return {
      id: sourceId,
      name: source?.name ?? 'Unknown',
      platform: source?.platform ?? 'web',
      credibility_score: source?.credibility_score ?? 0,
      health_status: source?.health_status ?? 'unverified',
      recent_content: contentRes.data.slice(0, 5).map((item) => ({
        id: item.id,
        title: item.title ?? null,
        captured_at: item.captured_at,
      })),
      topic_links: [],
      audit_log: auditRes.data.slice(0, 10).map((entry) => ({
        id: entry.id,
        old_score: entry.old_score,
        new_score: entry.new_score,
        reason: entry.reason,
        created_at: entry.created_at,
      })),
    }
  },

  clusterProvenance: (clusterId: string, topicId: string) =>
    api
      .get<ClusterProvenance>(`/api/v1/clusters/${clusterId}/provenance`, {
        params: { topic_id: topicId },
      })
      .then((r) => r.data),

  clusterFlow: (clusterId: string, topicId: string) =>
    api
      .get<ClusterFlow>(`/api/v1/clusters/${clusterId}/flow`, {
        params: { topic_id: topicId },
      })
      .then((r) => r.data),
}
