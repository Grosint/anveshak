/**
 * Link targets taken from scraped content.
 *
 * Whoever published an item chose its URL. Rendered straight into an href, a
 * `javascript:` or `data:` URL runs in the analyst's session on click, and
 * React 18 only warns about it. A relative URL would resolve against
 * Anveshak itself. Only absolute http and https URLs become links; anything
 * else returns undefined, and the caller shows the text without a link.
 */
export function externalHref(url: string | null | undefined): string | undefined {
  if (!url) return undefined
  try {
    const { protocol } = new URL(url.trim())
    return protocol === 'http:' || protocol === 'https:' ? url.trim() : undefined
  } catch {
    return undefined
  }
}
