import { getCsrfToken } from './csrf'
import { ApiError } from './errors'

interface ApiRequestOptions {
  method?: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE'
  body?: unknown
  signal?: AbortSignal
}

function retryAfterSeconds(header: string | null): number | undefined {
  if (header === null) return undefined
  if (/^\d+$/.test(header)) {
    const seconds = Number(header)
    return Number.isSafeInteger(seconds) ? seconds : undefined
  }
  if (!header.includes('GMT')) return undefined
  const timestamp = Date.parse(header)
  return Number.isNaN(timestamp) ? undefined : Math.max(0, Math.ceil((timestamp - Date.now()) / 1000))
}

export async function apiRequest<T = void>(
  path: `/${string}`,
  { method = 'GET', body, signal }: ApiRequestOptions = {},
): Promise<T> {
  const headers = new Headers({ Accept: 'application/json' })
  if (body !== undefined) headers.set('Content-Type', 'application/json')
  const csrfToken = getCsrfToken()
  if (method !== 'GET' && path !== '/auth/login' && csrfToken) {
    headers.set('X-CSRF-Token', csrfToken)
  }

  const serializedBody = body === undefined ? undefined : JSON.stringify(body)
  let response: Response
  try {
    response = await fetch(`/api${path}`, {
      method, headers, body: serializedBody, signal, mode: 'same-origin', credentials: 'same-origin',
    })
  } catch (error) {
    if (signal?.aborted) throw error
    throw new ApiError(0, 'network_error')
  }

  if (response.status === 204) return undefined as T
  const retryAfter = retryAfterSeconds(response.headers.get('Retry-After'))
  let data: unknown
  try {
    data = await response.json()
  } catch (error) {
    if (signal?.aborted) throw error
    throw new ApiError(response.status, 'unexpected_response', '', retryAfter)
  }
  if (response.ok) return data as T
  if (data && typeof data === 'object' && 'code' in data && 'message' in data &&
      typeof data.code === 'string' && typeof data.message === 'string') {
    throw new ApiError(response.status, data.code, data.message, retryAfter)
  }
  throw new ApiError(response.status, 'unexpected_response', '', retryAfter)
}
