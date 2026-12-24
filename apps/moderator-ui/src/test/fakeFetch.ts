import { vi } from 'vitest'
import type { FakeBackend } from '../../mock/fakeBackend'

export function installFakeFetch(backend: FakeBackend) {
  const origin = 'http://localhost'
  let sessionId: string | null = null

  const fakeFetch = vi.fn(async (input: string, init?: RequestInit): Promise<Response> => {
    const url = new URL(input, origin)
    init?.signal?.throwIfAborted()
    if (url.origin !== origin || !url.pathname.startsWith('/api/')) throw new TypeError('Unknown API URL')

    const includeCookies = init?.credentials !== 'omit'
    const headers = new Headers(init?.headers)
    headers.set('host', url.host)
    const method = init?.method ?? 'GET'
    if (method !== 'GET' && !headers.has('origin')) headers.set('origin', origin)
    const requestHeaders: Record<string, string> = {}
    headers.forEach((value, key) => { requestHeaders[key] = value })
    const response = backend.handle({
      method,
      path: url.pathname.slice('/api'.length),
      query: url.searchParams,
      headers: requestHeaders,
      sessionId: includeCookies ? sessionId : null,
      body: typeof init?.body === 'string' ? JSON.parse(init.body) : undefined,
    })
    if (includeCookies && response.session !== undefined) sessionId = response.session
    const responseHeaders = new Headers(response.headers)
    if (response.body !== undefined) responseHeaders.set('Content-Type', 'application/json')
    return new Response(response.body === undefined ? null : JSON.stringify(response.body), {
      status: response.status,
      headers: responseHeaders,
    })
  })
  vi.stubGlobal('fetch', fakeFetch)
  return fakeFetch
}
