/**
 * parseJsonObject parses text that is JSON once: a JWT payload or a
 * localStorage entry. JSONB values from the API arrive as objects (ADR 0012),
 * so nothing unwraps a second layer of encoding any more.
 */
import { describe, it, expect } from 'vitest'
import { parseJsonObject } from '../../lib/json'

describe('parseJsonObject', () => {
  it('parses a JSON object string', () => {
    expect(parseJsonObject('{"sub":"u-1"}')).toEqual({ sub: 'u-1' })
  })

  it('returns an object unchanged', () => {
    const value = { a: 1 }
    expect(parseJsonObject(value)).toBe(value)
  })

  it('does not unwrap a second layer of encoding', () => {
    expect(parseJsonObject(JSON.stringify(JSON.stringify({ a: 1 })))).toEqual({})
  })

  it('returns an empty object for null, malformed JSON and non-objects', () => {
    expect(parseJsonObject(null)).toEqual({})
    expect(parseJsonObject('{not json')).toEqual({})
    expect(parseJsonObject('[1,2]')).toEqual({})
  })
})
