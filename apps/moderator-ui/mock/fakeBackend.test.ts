import { beforeEach, describe, expect, it } from 'vitest'
import { createFakeBackend } from './fakeBackend'
import type { FakeRequest, FakeResponse } from './fakeBackend'
import type { LoginResponse, Role } from '../src/api/types'
import { fetchSession, login, logout } from '../src/api/auth'
import { getSubmission, listSubmissions } from '../src/api/submissions'
import { installFakeFetch } from '../src/test/fakeFetch'

describe('fake backend', () => {
  let now: number
  let backend: ReturnType<typeof createFakeBackend>

  beforeEach(() => {
    now = Date.UTC(2026, 10, 3)
    backend = createFakeBackend({ now: () => now })
    installFakeFetch(backend)
  })

  function signIn(username: Role = 'moderator') {
    return login({ username, password: username })
  }

  function request(method: string, path: string, options: Partial<FakeRequest> = {}): FakeResponse {
    return backend.handle({ method, path, query: new URLSearchParams(), headers: {}, sessionId: null, body: undefined, ...options })
  }

  it('allows sign-in, persists the session and invalidates it on logout', async () => {
    await expect(fetchSession()).resolves.toBeNull()
    const user = await signIn()
    await expect(fetchSession()).resolves.toEqual(user)
    await logout()
    await expect(fetchSession()).resolves.toBeNull()
  })

  it('rejects invalid credentials and temporarily rate-limits after five failures', async () => {
    const wrongCredentials = { username: 'moderator', password: '' }
    await expect(login(wrongCredentials)).rejects.toMatchObject({ status: 422, code: 'validation_error' })

    for (let attempt = 0; attempt < 5; attempt++) {
      await expect(login({ username: 'unknown', password: 'unknown' })).rejects.toMatchObject({
        status: 401, code: 'invalid_credentials',
      })
    }
    await expect(signIn()).rejects.toMatchObject({ status: 429, code: 'rate_limited', retryAfterSeconds: 30 })
    now += 20_000
    await expect(signIn()).rejects.toMatchObject({ status: 429, retryAfterSeconds: 10 })
    now += 10_000
    await expect(signIn()).resolves.toMatchObject({ role: 'moderator' })
  })

  it('rejects a foreign origin and logout without the session CSRF token', () => {
    const username = 'moderator'
    const body = { username, password: username }
    const headers = { host: 'localhost', 'content-type': 'application/json' }
    const foreign = request('POST', '/auth/login', { body, headers: { ...headers, origin: 'http://example.test' } })
    expect(foreign).toMatchObject({ status: 403, body: { code: 'csrf_failed' } })

    const session = request('POST', '/auth/login', { body, headers: { ...headers, origin: 'http://localhost' } })
    expect(session.status).toBe(200)
    const sessionId = session.session
    expect(request('POST', '/auth/logout', { sessionId }).status).toBe(403)
    expect(request('POST', '/auth/logout', { sessionId, headers: { 'x-csrf-token': crypto.randomUUID() } }).status).toBe(403)
    const token = (session.body as LoginResponse).csrf_token
    expect(request('POST', '/auth/logout', { sessionId, headers: { 'x-csrf-token': token } })).toEqual({
      status: 204, session: null,
    })
  })

  it('expires the session without renewal by /auth/me', async () => {
    backend = createFakeBackend({ now: () => now, sessionTtlMs: 30_000 })
    installFakeFetch(backend)
    await signIn()
    now += 29_999
    await expect(fetchSession()).resolves.toMatchObject({ role: 'moderator' })
    now += 1
    await expect(fetchSession()).resolves.toBeNull()
    await expect(listSubmissions()).rejects.toMatchObject({ status: 401 })
  })

  it('returns all 45 submissions in sorted pages and keeps details out of the list', async () => {
    await signIn()
    const first = await listSubmissions()
    expect(first.items).toHaveLength(20)
    const second = await listSubmissions({ cursor: first.next_cursor! })
    expect(second.items).toHaveLength(20)
    const third = await listSubmissions({ cursor: second.next_cursor! })
    expect(third.items).toHaveLength(5)
    expect(third.next_cursor).toBeNull()

    const items = [...first.items, ...second.items, ...third.items]
    expect(new Set(items.map(({ id }) => id)).size).toBe(45)
    expect(items.map(({ created_at, id }) => `${created_at}:${id}`)).toEqual(
      items.map(({ created_at, id }) => `${created_at}:${id}`).sort().reverse(),
    )
    expect(items.at(-2)?.created_at).toBe(items.at(-1)?.created_at)
    expect(items[0]).not.toHaveProperty('history')
    expect(items[0]).not.toHaveProperty('consent')
  })

  it('filters pages and rejects foreign or malformed cursors and invalid limits', async () => {
    await signIn('admin')
    const first = await listSubmissions({ status: 'approved', limit: 2 })
    expect(first.items).toHaveLength(2)
    expect(first.items.every(({ status }) => status === 'approved')).toBe(true)
    const next = await listSubmissions({ status: 'approved', cursor: first.next_cursor!, limit: 2 })
    expect(next.items).toHaveLength(2)
    expect(next.items[0].id).not.toBe(first.items[0].id)
    await expect(listSubmissions({ status: 'rejected', cursor: first.next_cursor! })).rejects.toMatchObject({ status: 422 })
    await expect(listSubmissions({ cursor: 'invalid' })).rejects.toMatchObject({ status: 422 })
    await expect(listSubmissions({ limit: 101 })).rejects.toMatchObject({ status: 422 })
    await expect(listSubmissions({ limit: 1.5 })).rejects.toMatchObject({ status: 422 })
  })

  it('rejects the organizer role for both list and detail', async () => {
    await signIn('organizer')
    await expect(listSubmissions()).rejects.toMatchObject({ status: 403, code: 'forbidden' })
    await expect(getSubmission('00000000-0000-4000-8000-000000000001')).rejects.toMatchObject({ status: 403 })
  })

  it('returns details and distinguishes malformed and missing UUIDs', async () => {
    await signIn()
    const page = await listSubmissions({ limit: 1 })
    const detail = await getSubmission(page.items[0].id)
    expect(detail.history.length).toBeGreaterThan(1)
    expect(detail.consent).not.toBeNull()
    await expect(getSubmission('invalid/identifier')).rejects.toMatchObject({ status: 422 })
    await expect(getSubmission('..')).rejects.toMatchObject({ status: 422 })
    await expect(getSubmission(crypto.randomUUID())).rejects.toMatchObject({ status: 404 })
  })
})
