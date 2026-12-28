/**
 * Settings dashboard bar charts - issue #80.
 *
 * Recharts drops category labels it thinks will collide, which left the
 * largest Top Entities bar unlabelled. Every bar must carry a label, and an
 * entity name cut short to fit the axis must stay readable in full on hover.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { cloneElement } from 'react'
import { render, fireEvent, waitFor } from '@testing-library/react'
import { TopEntitiesChart } from '../../components/analytics/TopEntitiesChart'
import { LanguageBreakdownChart } from '../../components/analytics/LanguageBreakdownChart'

// A dashboard card is about 544px wide inside the two-column grid at 1440px.
const CARD_PLOT_WIDTH = 544

// jsdom reports every container as zero-sized. Hand the chart the width a
// 1440px layout gives it and the height the component asked for.
vi.mock('recharts', async () => {
  const actual = await vi.importActual<any>('recharts')
  actual.Bar.defaultProps = { ...actual.Bar.defaultProps, isAnimationActive: false }
  return {
    ...actual,
    ResponsiveContainer: ({ children, height }: any) => (
      <div style={{ width: CARD_PLOT_WIDTH, height }}>
        {cloneElement(children, { width: CARD_PLOT_WIDTH, height })}
      </div>
    ),
  }
})

// Recharts sizes each tick label by measuring it in a hidden span, and jsdom
// measures every string as 0x0, so labels never collide and none is ever
// dropped. Give the span a 10px font's real size so collisions happen as
// they do in a browser.
const realGetBoundingClientRect = HTMLElement.prototype.getBoundingClientRect

beforeEach(() => {
  HTMLElement.prototype.getBoundingClientRect = function (this: HTMLElement) {
    if (this.id === 'recharts_measurement_span') {
      const width = (this.textContent ?? '').length * 6
      return { width, height: 13, top: 0, left: 0, right: width, bottom: 13, x: 0, y: 0, toJSON: () => ({}) } as DOMRect
    }
    return realGetBoundingClientRect.call(this)
  }
})

afterEach(() => {
  HTMLElement.prototype.getBoundingClientRect = realGetBoundingClientRect
})

function tickLabels(container: HTMLElement): string[] {
  return Array.from(container.querySelectorAll('.recharts-yAxis .recharts-cartesian-axis-tick-value'))
    .map((el) => el.textContent ?? '')
}

// Fifteen entities, the most the chart shows, led by one far larger than the
// rest as on a real deployment.
const ENTITIES = [
  'india', 'delhi', 'indian', 'cjp', 'mumbai', 'us', 'new delhi', 'cbse',
  'kolkata', 'pune', 'hindustan times', 'papri chanda', 'bihar board 12th',
  'amazon', 'ht premium articles for subscribers',
].map((entity_text, i) => ({
  entity_type: 'GPE',
  entity_text,
  mention_count: i === 0 ? 180000 : 40000 - i * 2000,
}))

const LANGUAGES = ['en', 'hi', 'ur', 'id', 'af', 'gu', 'de', 'ta', 'fr']
  .map((language, i) => ({ language, count: 22000 - i * 2400 }))

describe('TopEntitiesChart', () => {
  it('labels every bar, including the largest', () => {
    const { container } = render(<TopEntitiesChart data={ENTITIES} />)

    const labels = tickLabels(container)

    expect(labels).toHaveLength(ENTITIES.length)
    expect(labels[0]).toBe('india')
    for (const { entity_text } of ENTITIES.slice(0, -1)) {
      expect(labels).toContain(entity_text)
    }
  })

  it('shortens a long entity name so it fits on one line', () => {
    const { container } = render(<TopEntitiesChart data={ENTITIES} />)

    const longest = tickLabels(container).at(-1)

    expect(longest).toBe('ht premium artic…')
  })

  it('keeps the full name of a shortened label on hover', () => {
    const { container } = render(<TopEntitiesChart data={ENTITIES} />)

    const titles = Array.from(container.querySelectorAll('.recharts-yAxis title'))
      .map((el) => el.textContent)

    expect(titles).toContain('ht premium articles for subscribers')
  })

  it('names the full entity in the bar tooltip', async () => {
    const { container } = render(<TopEntitiesChart data={ENTITIES} />)
    const wrapper = container.querySelector('.recharts-wrapper') as HTMLElement
    const lastBar = Array.from(container.querySelectorAll('.recharts-bar-rectangle path')).at(-1) as SVGElement
    const y = Number(lastBar.getAttribute('y')) + Number(lastBar.getAttribute('height')) / 2

    fireEvent.mouseMove(wrapper, { clientX: 300, clientY: y, pageX: 300, pageY: y })

    await waitFor(() => {
      const tooltip = container.querySelector('.recharts-tooltip-label')
      expect(tooltip?.textContent).toBe('ht premium articles for subscribers')
    })
  })
})

describe('LanguageBreakdownChart', () => {
  // The chart grows a row per language, so labels stop colliding even without
  // interval={0}. This guards the result, which either fix alone delivers.
  it('labels every bar', () => {
    const { container } = render(<LanguageBreakdownChart data={LANGUAGES} />)

    expect(tickLabels(container)).toEqual(LANGUAGES.map((l) => l.language))
  })
})
