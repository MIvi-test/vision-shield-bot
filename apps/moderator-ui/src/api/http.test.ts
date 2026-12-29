import { beforeEach, describe, expect, it } from 'vitest'
import { createFakeBackend } from '../../mock/fakeBackend'
import type { FakeBackend } from '../../mock/fakeBackend'
import { installFakeFetch } from '../test/fakeFetch'
import { fetchSession, login, logout } from './auth'
import { clearCsrfToken, getCsrfToken, setCsrfToken } from './csrf'
import { ApiError, errorText } from './errors'
import { apiRequest } from './http'

describe('apiRequest', () => {
  let backend: FakeBackend
  let fetch: ReturnType<typeof installFakeFetch>

  beforeEach(() => {
    backend = createFakeBackend()
    fetch = installFakeFetch(backend)
  })

  it('restricts requests and cookies to the same origin and attaches CSRF only to writes other than login', async () => {
    setCsrfToken(crypto.randomUUID())
    const username = 'moderator'
    const credentials = { username, password: username }
    await expect(login(credentials)).resolves.toMatchObject({ role: 'moderator' })
    const [path, init] = fetch.mock.calls[0]
    const loginHeaders = new Headers(init?.headers)
    expect(path).toBe('/api/auth/login')
    expect(init).toMatchObject({
      method: 'POST', mode: 'same-origin', credentials: 'same-origin', body: JSON.stringify(credentials),
    })
    expect(loginHeaders.get('accept')).toBe('application/json')
    expect(loginHeaders.get('content-type')).toBe('application/json')
    expect(loginHeaders.has('x-csrf-token')).toBe(false)

    const sessionToken = getCsrfToken()
    expect(sessionToken).toBeTruthy()
    clearCsrfToken()
    await expect(fetchSession()).resolves.toMatchObject({ username })
    expect(getCsrfToken()).toBe(sessionToken)
    expect(new Headers(fetch.mock.calls[1][1]?.headers).has('x-csrf-token')).toBe(false)

    await expect(apiRequest('/auth/logout', { method: 'POST' })).resolves.toBeUndefined()
    expect(new Headers(fetch.mock.calls[2][1]?.headers).get('x-csrf-token')).toBe(sessionToken)
    await expect(fetchSession()).resolves.toBeNull()
    expect(getCsrfToken()).toBeUndefined()
  })

  it('clears the token when logout succeeds', async () => {
    const username = 'moderator'
    await login({ username, password: username })
    await logout()
    expect(getCsrfToken()).toBeUndefined()
  })

  it('converts an API error body into an ApiError', async () => {
    const request = apiRequest('/auth/me')
    await expect(request).rejects.toBeInstanceOf(ApiError)
    await expect(request).rejects.toMatchObject({ status: 401, code: 'unauthorized' })
  })

  it('maps a failed fetch to network_error and preserves cancellation', async () => {
    fetch.mockRejectedValueOnce(new TypeError('Network unavailable'))
    await expect(apiRequest('/auth/me')).rejects.toMatchObject({ status: 0, code: 'network_error' })

    const controller = new AbortController()
    controller.abort()
    await expect(apiRequest('/auth/me', { signal: controller.signal })).rejects.toMatchObject({ name: 'AbortError' })
  })

  it('maps non-JSON and invalid error responses to unexpected_response', async () => {
    fetch.mockResolvedValueOnce(new Response('<html></html>', { status: 200 }))
    await expect(apiRequest('/auth/me')).rejects.toMatchObject({ status: 200, code: 'unexpected_response' })

    backend.failNext({ method: 'GET', path: '/auth/me' }, { status: 500, body: { message: 'Unexpected' } })
    await expect(apiRequest('/auth/me')).rejects.toMatchObject({ status: 500, code: 'unexpected_response' })
  })

  it('reads Retry-After and includes it in the localized message', async () => {
    backend.failNext({ method: 'POST', path: '/auth/login' }, {
      status: 429,
      body: { code: 'rate_limited', message: 'Too many attempts' },
      headers: { 'Retry-After': '30' },
    })
    const request = apiRequest('/auth/login', { method: 'POST' })
    await expect(request).rejects.toMatchObject({ status: 429, code: 'rate_limited', retryAfterSeconds: 30 })
    expect(errorText(await request.catch((error: unknown) => error))).toBe('Слишком много попыток. Повторите через 30 с.')
  })
})
