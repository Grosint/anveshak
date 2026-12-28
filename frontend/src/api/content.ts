import api from './client'
import type { VisionResult } from './vision'

export interface SentimentScore {
  compound: number
  positive: number
  negative: number
  neutral: number
}

export interface ContentItem {
  id: string
  url: string
  title?: string | null
  clean_text: string
  translated_text?: string | null
  translation_model?: string | null
  language: string
  credibility_score_at_capture: number
  captured_at: string
  // When the platform said it was published. NULL means the platform gave no
  // timestamp, which is not the same as it being published when we collected it.
  published_at?: string | null
  backfilled: boolean
  duplicate_count?: number
  sentiment?: SentimentScore | null
  keywords?: string[] | null
  topic_relevance_score?: number | null
  // Engine C: scam template match
  scam_template?: string | null
  template_confidence?: number | null
  // Vision analysis indicator (from content list SQL)
  has_vision?: boolean
  // The verdict decided at insert, and the rule that decided it (ADR 0011).
  // A low_quality item reaches the feed only when include_low_quality is set.
  content_quality?: 'good' | 'low_quality'
  quality_gate?: string | null
  // Detail-only fields (GET /api/v1/content/{id})
  source_name?: string
  platform?: string
  content_hash?: string
  topic_id?: string
  source_id?: string
  extracted_entities?: Entity[]
}

export interface Entity {
  id: string
  entity_type: string
  entity_text: string
  confidence: number
  language: string
  created_at: string
}

export interface SearchResult extends Omit<ContentItem, 'backfilled' | 'extracted_entities'> {
  similarity_score: number
}

export interface ContentFilters {
  language?: string
  credibility_min?: number
  date_from?: string
  date_to?: string
  has_embedding?: boolean
  sentiment?: 'positive' | 'negative' | 'neutral'
  sort_by?: 'captured_at' | 'relevance'
  // Show items hidden by the quality verdict, each with the gate that hid it.
  include_low_quality?: boolean
}

export const contentApi = {
  // Date bounds go to the server so they filter the topic, not the loaded page.
  // The server reads them as publication time, falling back to capture time.
  list: (topicId: string, offset = 0, limit = 50, filters: ContentFilters = {}) =>
    api
      .get<ContentItem[]>(`/api/v1/topics/${topicId}/content`, {
        params: {
          offset,
          limit,
          ...(filters.sentiment ? { sentiment: filters.sentiment } : {}),
          ...(filters.sort_by ? { sort_by: filters.sort_by } : {}),
          ...(filters.date_from ? { date_from: filters.date_from } : {}),
          ...(filters.date_to ? { date_to: filters.date_to } : {}),
          ...(filters.include_low_quality ? { include_low_quality: true } : {}),
        },
      })
      .then((r) => r.data),

  get: (contentId: string) =>
    api.get<ContentItem>(`/api/v1/content/${contentId}`).then((r) => r.data),

  search: (q: string, topicId: string) =>
    api.get<SearchResult[]>('/api/v1/search', { params: { q, topic_id: topicId } }).then((r) => r.data),

  getVision: (contentId: string): Promise<VisionResult[]> =>
    api.get<VisionResult[]>(`/api/v1/content/${contentId}/vision`).then((r) => r.data),
}
