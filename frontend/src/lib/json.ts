/**
 * Parsing JSON text that arrived without a type: a JWT payload, a
 * localStorage entry.
 *
 * JSONB values from the API are already objects (ADR 0012) and need no
 * parsing; read their fields with `asText` or `asNumber` from `./scalar`.
 * `JSON.parse` returns `any`, so nothing past this module handles a raw parse
 * result.
 */

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

/**
 * `raw` as an object.
 *
 * Returns an empty object for null, malformed JSON, or a value that parses to
 * something other than an object, so a call site can read fields without a
 * try/catch.
 */
export function parseJsonObject(raw: unknown): Record<string, unknown> {
  if (isRecord(raw)) return raw
  if (typeof raw !== 'string') return {}
  let parsed: unknown
  try {
    parsed = JSON.parse(raw)
  } catch {
    return {}
  }
  return isRecord(parsed) ? parsed : {}
}
