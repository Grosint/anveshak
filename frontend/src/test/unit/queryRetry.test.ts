import { describe, it, expect } from 'vitest'
import { shouldRetryQuery } from '../../lib/apiError'

const refused = (status: number) => ({ response: { status, data: { detail: 'no' } } })

describe('shouldRetryQuery', () => {
  it.each([400, 401, 403, 404, 422])('never retries a %i, which fails the same way again', (status) => {
    expect(shouldRetryQuery(0, refused(status))).toBe(false)
  })

  it.each([408, 429, 500, 503])('retries a %i up to twice', (status) => {
    expect(shouldRetryQuery(0, refused(status))).toBe(true)
    expect(shouldRetryQuery(1, refused(status))).toBe(true)
    expect(shouldRetryQuery(2, refused(status))).toBe(false)
  })

  it('retries a network failure that got no response', () => {
    expect(shouldRetryQuery(0, new Error('Network Error'))).toBe(true)
  })
})
