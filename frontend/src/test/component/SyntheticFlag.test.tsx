/**
 * Every surface that flags a cluster or item as possibly synthetic must use
 * the same likelihood wording (architectural rule 7: a deepfake score is a
 * probability, never a verdict). Issue #74: the narrative card said
 * "Likely synthetic" while the provenance panel said "Deepfake Detected".
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { ProvenanceProvider } from '../../contexts/ProvenanceContext'
import type { ClusterProvenance } from '../../api/provenance'
import type { IntelCluster } from '../../api/intelligence'

const mockClusterProvenance = vi.fn<() => Promise<ClusterProvenance>>()
vi.mock('../../api/provenance', () => ({
  provenanceApi: {
    clusterProvenance: (...args: unknown[]) => mockClusterProvenance(...(args as [])),
  },
}))
vi.mock('../../components/provenance/FlowGraph', () => ({ default: () => null }))

const { NarrativeCards } = await import('../../components/intelligence/NarrativeCards')
const { default: ClusterDetail } = await import('../../components/provenance/ClusterDetail')
const { SyntheticFlag } = await import('../../components/vision/SyntheticFlag')

const FLAG_TEXT = '⚠ Likely synthetic'
// Any yes/no deepfake verdict, as opposed to a likelihood.
const VERDICT = /deepfake detected|is a deepfake|confirmed (deepfake|synthetic)|synthetic detected/i

function wrapper({ children }: { children: React.ReactNode }) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } })
  return (
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <ProvenanceProvider>{children}</ProvenanceProvider>
      </MemoryRouter>
    </QueryClientProvider>
  )
}

function makeCluster(maxDeepfakeScore: number | null): IntelCluster {
  return {
    id: 'c1',
    label: 'Protests against education policy reforms',
    item_count: 40,
    isc: 4,
    executive_summary: null,
    created_at: '2026-10-01T00:00:00Z',
    growth_24h: 0,
    growth_rate: 0,
    max_deepfake_score: maxDeepfakeScore,
  }
}

function makeClusterProvenance(
  maxDeepfakeScore: number | null,
  itemScores: Array<number | null> = [],
): ClusterProvenance {
  return {
    id: 'c1',
    label: 'Protests against education policy reforms',
    item_count: 40,
    isc: 4,
    executive_summary: null,
    created_at: '2026-10-01T00:00:00Z',
    growth_24h: 0,
    max_deepfake_score: maxDeepfakeScore,
    items: itemScores.map((score, i) => ({
      id: `ci-${i}`,
      title: `Item ${i}`,
      clean_text: 'text',
      captured_at: '2026-10-01T00:00:00Z',
      platform: 'web',
      source_name: 'Src',
      source_id: 's-1',
      deepfake_score: score,
    })),
    identifiers: [],
    signal: null,
    source_spread: [],
    linked_tracker: null,
  }
}

describe('SyntheticFlag', () => {
  it('renders the likelihood wording at or above the flag threshold', () => {
    render(<SyntheticFlag score={0.7} />)
    expect(screen.getByText(FLAG_TEXT)).toBeInTheDocument()
  })

  it('renders nothing below the flag threshold', () => {
    const { container } = render(<SyntheticFlag score={0.69} />)
    expect(container.innerHTML).toBe('')
  })

  it('renders nothing when the score is missing', () => {
    const { container } = render(<SyntheticFlag score={null} />)
    expect(container.innerHTML).toBe('')
  })
})

describe('Synthetic flag wording across surfaces', () => {
  beforeEach(() => {
    mockClusterProvenance.mockReset()
  })

  it('narrative card and provenance panel use the same wording for the same cluster', async () => {
    mockClusterProvenance.mockResolvedValue(makeClusterProvenance(0.86, [0.86]))

    const card = render(<NarrativeCards clusters={[makeCluster(0.86)]} onSelect={vi.fn()} />, { wrapper })
    expect(card.getByText(FLAG_TEXT)).toBeInTheDocument()
    card.unmount()

    render(<ClusterDetail clusterId="c1" topicId="t1" />, { wrapper })
    expect(await screen.findByText(FLAG_TEXT)).toBeInTheDocument()
    expect(screen.queryByText(VERDICT)).not.toBeInTheDocument()
  })

  it('provenance panel flags from the cluster-wide maximum, not only the loaded items', async () => {
    // The timeline holds the oldest 30 items; the synthetic one can sit beyond
    // that window while the narrative card, which reads the cluster maximum,
    // still flags it.
    mockClusterProvenance.mockResolvedValue(makeClusterProvenance(0.91, [null, 0.1]))

    render(<ClusterDetail clusterId="c1" topicId="t1" />, { wrapper })
    expect(await screen.findByText(FLAG_TEXT)).toBeInTheDocument()
  })

  it('provenance panel shows no flag when the cluster maximum is below threshold', async () => {
    mockClusterProvenance.mockResolvedValue(makeClusterProvenance(0.4, [0.4]))

    render(<ClusterDetail clusterId="c1" topicId="t1" />, { wrapper })
    expect(await screen.findByText('Narrative Cluster')).toBeInTheDocument()
    expect(screen.queryByText(FLAG_TEXT)).not.toBeInTheDocument()
  })
})
