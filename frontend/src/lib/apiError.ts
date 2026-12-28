/**
 * Reading a failed API call.
 *
 * Every route in `services/api` reports a failure as `{"detail": "..."}`, so
 * these two helpers are the only place that shape is spelled out. They take
 * `unknown` because a rejected promise carries no type, and they read the
 * error structurally rather than through `instanceof AxiosError`, since a
 * rejection can also come from a test mock or a non-axios caller.
 */

interface ApiErrorShape {
  response?: {
    status?: number
    data?: {
      detail?: string
    }
  }
}

/** The `detail` the API reported, or `fallback` when it reported none. */
export function apiErrorDetail(error: unknown, fallback: string): string {
  const detail = (error as ApiErrorShape | null | undefined)?.response?.data?.detail
  return typeof detail === 'string' && detail.length > 0 ? detail : fallback
}

/** The HTTP status the API replied with, or null when the call never got one. */
export function apiErrorStatus(error: unknown): number | null {
  const status = (error as ApiErrorShape | null | undefined)?.response?.status
  return typeof status === 'number' ? status : null
}

const MAX_QUERY_RETRIES = 2
// A timeout or rate limit can clear by itself; any other 4xx fails the same way again.
const RETRYABLE_CLIENT_STATUSES = new Set([408, 429])

/**
 * The React Query `retry` policy. Retrying a refusal such as a 403 only
 * repeats it in the console and holds the page on a spinner for seconds
 * before it can show why.
 */
export function shouldRetryQuery(failureCount: number, error: unknown): boolean {
  if (failureCount >= MAX_QUERY_RETRIES) return false
  const status = apiErrorStatus(error)
  if (status !== null && status >= 400 && status < 500) {
    return RETRYABLE_CLIENT_STATUSES.has(status)
  }
  return true
}
