/**
 * Source Spread flow graph, issue #68.
 *
 * The graph sits in the provenance panel, about 390px wide. It drew every
 * source on one horizontal line, so names ran into each other and none could
 * be read. Each source now gets its own row, ranked by first publication, so
 * a label can never collide with another one however many sources there are.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import FlowGraph from '../../components/provenance/FlowGraph'
import type { ClusterFlow, FlowNode } from '../../api/provenance'

const mockClusterFlow = vi.fn()
vi.mock('../../api/provenance', () => ({
  provenanceApi: { clusterFlow: (...args: unknown[]) => mockClusterFlow(...args) },
}))

function renderGraph() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } })
  return render(
    <QueryClientProvider client={client}>
      <FlowGraph clusterId="cluster-1" topicId="topic-1" />
    </QueryClientProvider>,
  )
}

function node(id: string, name: string, firstSeen: string, platform = 'web', itemCount = 2): FlowNode {
  return { id, name, platform, first_seen: firstSeen, item_count: itemCount }
}

// The ten sources of "Youth Grievance: Mahabharata, cjp", the widest of the
// three clusters named in the issue.
const TEN_SOURCES: FlowNode[] = [
  node('s1', 'TruthStream Bharat', '2026-05-22T05:30:00Z'),
  node('s2', 'The Daily Ledger', '2026-05-22T05:30:00Z', 'web', 5),
  node('s3', 'Capital Herald', '2026-05-29T05:30:00Z'),
  node('s4', 'Meridian Wire', '2026-05-29T05:30:00Z', 'web', 1),
  node('s5', 'Jan Pulse Daily', '2026-05-29T05:30:00Z', 'web', 1),
  node('s6', 'CJP Yuva Morcha', '2026-07-10T05:30:00Z', 'telegram'),
  node('s7', 'CJP Voice', '2026-07-17T05:30:00Z', 'web', 3),
  node('s8', 'Samachar 24', '2026-07-24T05:30:00Z', 'web', 1),
  node('s9', 'Vidarbha Times', '2026-07-24T05:30:00Z'),
  node('s10', 'Fact Check Desk', '2026-07-31T05:30:00Z', 'web', 1),
]

function flow(nodes: FlowNode[], shared: ClusterFlow['shared_identifier_edges'] = []): ClusterFlow {
  return { cluster_id: 'cluster-1', nodes, temporal_edges: [], shared_identifier_edges: shared }
}

describe('FlowGraph (Source Spread)', () => {
  beforeEach(() => {
    mockClusterFlow.mockReset()
  })

  it('shows every source as its own label, so the declutter never drops one', async () => {
    mockClusterFlow.mockResolvedValue(flow(TEN_SOURCES))
    renderGraph()

    const rows = await screen.findAllByTestId('flow-source')
    expect(rows).toHaveLength(TEN_SOURCES.length)
    for (const src of TEN_SOURCES) {
      const label = screen.getByText(src.name)
      // The full name stays available on hover when the row truncates it.
      expect(label.closest('[title]')?.getAttribute('title')).toContain(src.name)
    }
  })

  it('ranks sources by first publication, top to bottom', async () => {
    const shuffled = [TEN_SOURCES[5], TEN_SOURCES[0], TEN_SOURCES[9], TEN_SOURCES[2]]
    mockClusterFlow.mockResolvedValue(flow(shuffled))
    renderGraph()

    const rows = await screen.findAllByTestId('flow-source')
    expect(rows.map((r) => r.getAttribute('data-source-id'))).toEqual(['s1', 's3', 's6', 's10'])
  })

  it('shows the gap since the previous source instead of edge annotations', async () => {
    mockClusterFlow.mockResolvedValue(flow(TEN_SOURCES.slice(0, 6)))
    renderGraph()

    const rows = await screen.findAllByTestId('flow-source')
    expect(within(rows[0]).queryByText(/^\+/)).toBeNull()
    expect(within(rows[1]).getByText('+0h')).toBeInTheDocument()
    expect(within(rows[2]).getByText('+7d')).toBeInTheDocument()
    expect(within(rows[5]).getByText('+42d')).toBeInTheDocument()
  })

  it('shows platform once per source, as a badge rather than a second label', async () => {
    mockClusterFlow.mockResolvedValue(flow(TEN_SOURCES))
    renderGraph()

    await screen.findAllByTestId('flow-source')
    expect(screen.getAllByText('Web')).toHaveLength(9)
    expect(screen.getAllByText('Telegram')).toHaveLength(1)
    expect(screen.queryByText('WEB')).toBeNull()
  })

  it('strips the scheme and path from a source named by its URL', async () => {
    mockClusterFlow.mockResolvedValue(flow([node('u1', 'https://www.example.org/feed/rss', '2026-05-22T05:30:00Z')]))
    renderGraph()

    expect(await screen.findByText('example.org')).toBeInTheDocument()
  })

  it('sizes the canvas to its rows, leaving no empty band', async () => {
    mockClusterFlow.mockResolvedValue(flow(TEN_SOURCES.slice(0, 3)))
    renderGraph()

    await screen.findAllByTestId('flow-source')
    const canvas = screen.getByTestId('flow-canvas')
    const rowsHeight = Number(canvas.getAttribute('data-row-height')) * 3
    expect(Number(canvas.getAttribute('height'))).toBe(rowsHeight)
  })

  it('draws one arc per shared-identifier pair, named on hover', async () => {
    mockClusterFlow.mockResolvedValue(
      flow(TEN_SOURCES.slice(0, 4), [
        { source: 's1', target: 's3', edge_type: 'shared_identifier', shared_count: 3 },
        { source: 's2', target: 's4', edge_type: 'shared_identifier', shared_count: 1 },
      ]),
    )
    renderGraph()

    await screen.findAllByTestId('flow-source')
    const arcs = screen.getAllByTestId('flow-shared-arc')
    expect(arcs).toHaveLength(2)
    expect(arcs[0].textContent).toBe('TruthStream Bharat and Capital Herald share 3 identifiers')
    expect(arcs[1].textContent).toBe('The Daily Ledger and Meridian Wire share 1 identifier')
  })

  it('highlights only the arcs of the source under the pointer', async () => {
    mockClusterFlow.mockResolvedValue(
      flow(TEN_SOURCES.slice(0, 4), [
        { source: 's1', target: 's3', edge_type: 'shared_identifier', shared_count: 3 },
        { source: 's2', target: 's4', edge_type: 'shared_identifier', shared_count: 1 },
      ]),
    )
    renderGraph()

    const rows = await screen.findAllByTestId('flow-source')
    fireEvent.mouseEnter(rows[2])
    const arcs = screen.getAllByTestId('flow-shared-arc')
    expect(arcs[0].getAttribute('data-state')).toBe('active')
    expect(arcs[1].getAttribute('data-state')).toBe('dimmed')

    fireEvent.mouseLeave(rows[2])
    expect(arcs[0].getAttribute('data-state')).toBe('idle')
  })

  it('ignores a shared edge that names a source outside the cluster', async () => {
    mockClusterFlow.mockResolvedValue(
      flow(TEN_SOURCES.slice(0, 2), [
        { source: 's1', target: 'gone', edge_type: 'shared_identifier', shared_count: 2 },
      ]),
    )
    renderGraph()

    await screen.findAllByTestId('flow-source')
    expect(screen.queryAllByTestId('flow-shared-arc')).toHaveLength(0)
  })

  it('keeps a handle that is not a URL whole', async () => {
    mockClusterFlow.mockResolvedValue(flow([node('r1', 'r/india', '2026-05-22T05:30:00Z', 'reddit')]))
    renderGraph()

    expect(await screen.findByText('r/india')).toBeInTheDocument()
  })

  it('treats a shared edge with no count as one identifier', async () => {
    mockClusterFlow.mockResolvedValue(
      flow(TEN_SOURCES.slice(0, 2), [{ source: 's1', target: 's2', edge_type: 'shared_identifier' }]),
    )
    renderGraph()

    await screen.findAllByTestId('flow-source')
    expect(screen.getByTestId('flow-shared-arc').textContent).toBe(
      'TruthStream Bharat and The Daily Ledger share 1 identifier',
    )
  })

  it('shows an empty state when the cluster has no sources', async () => {
    mockClusterFlow.mockResolvedValue(flow([]))
    renderGraph()

    expect(await screen.findByText('No flow data')).toBeInTheDocument()
  })
})
