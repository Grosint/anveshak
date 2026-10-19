/**
 * Scraped URLs as link targets.
 *
 * A content item's URL is chosen by whoever published it. Rendered straight
 * into an href, `javascript:` runs in the analyst's session on click, and
 * React 18 only warns about it.
 */
import { describe, it, expect } from 'vitest'
import { externalHref } from '../../lib/url'

describe('externalHref', () => {
  it('keeps an http or https URL', () => {
    expect(externalHref('https://example.com/a?b=1')).toBe('https://example.com/a?b=1')
    expect(externalHref('http://example.com')).toBe('http://example.com')
  })

  it('refuses a script or data URL, whatever its case or padding', () => {
    expect(externalHref('javascript:alert(1)')).toBeUndefined()
    expect(externalHref('  JavaScript:alert(1)')).toBeUndefined()
    expect(externalHref('data:text/html,<script>alert(1)</script>')).toBeUndefined()
    expect(externalHref('vbscript:msgbox(1)')).toBeUndefined()
  })

  it('refuses a relative or malformed URL, which would resolve against Anveshak itself', () => {
    expect(externalHref('/api/v1/topics')).toBeUndefined()
    expect(externalHref('not a url')).toBeUndefined()
  })

  it('refuses nothing at all', () => {
    expect(externalHref(null)).toBeUndefined()
    expect(externalHref(undefined)).toBeUndefined()
    expect(externalHref('')).toBeUndefined()
  })
})
