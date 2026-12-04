import type {
  ApiErrorBody, CurrentUser, LoginRequest, LoginResponse, Role, SubmissionDetail, SubmissionPage,
} from '../src/api/types.ts'
import { createSubmissions, submissionStatuses } from './fixtures.ts'

export interface FakeRequest {
  method: string
  path: string
  query: URLSearchParams
  headers: Record<string, string>
  sessionId: string | null
  body: unknown
}

export interface FakeResponse {
  status: number
  body?: unknown
  headers?: Record<string, string>
  session?: string | null
}

interface FakeBackendOptions {
  now?: () => number
  sessionTtlMs?: number
  submissions?: SubmissionDetail[]
}

type RequestMatch = Pick<FakeRequest, 'method' | 'path'>

export interface FakeBackend {
  handle(request: FakeRequest): FakeResponse
  failNext(match: RequestMatch, response: FakeResponse): void
}

interface Session {
  loginResponse: LoginResponse
  expiresAt: number
}

const users = new Map<Role, CurrentUser>([
  ['moderator', { id: '00000000-0000-4000-8000-000000000101', username: 'moderator', role: 'moderator' }],
  ['admin', { id: '00000000-0000-4000-8000-000000000102', username: 'admin', role: 'admin' }],
  ['organizer', { id: '00000000-0000-4000-8000-000000000103', username: 'organizer', role: 'organizer' }],
])
const allowedStatuses = new Set<string>(submissionStatuses)
const uuidPattern = /^[\da-f]{8}(-[\da-f]{4}){3}-[\da-f]{12}$/i
const cooldownSeconds = 30

function error(status: number, code: ApiErrorBody['code'], message: string): FakeResponse {
  const body: ApiErrorBody = { code, message }
  return { status, body }
}

function validationError(): FakeResponse {
  return error(422, 'validation_error', 'Неверные параметры запроса.')
}

function isLoginRequest(body: unknown): body is LoginRequest {
  if (!body || typeof body !== 'object' || Object.keys(body).length !== 2) return false
  if (!('username' in body) || !('password' in body)) return false
  return typeof body.username === 'string' && [...body.username].length >= 1 &&
    [...body.username].length <= 64 && typeof body.password === 'string' &&
    [...body.password].length >= 1 && [...body.password].length <= 256
}

function isSameOrigin(headers: Record<string, string>): boolean {
  const source = headers.origin ?? headers.referer
  if (source === undefined) return true
  try {
    const origin = new URL(source).origin
    return origin === new URL(`http://${headers.host}`).origin &&
      (headers.origin === undefined || headers.origin === origin)
  } catch {
    return false
  }
}

function readCursor(cursor: string, filter: string | null): number | undefined {
  if (cursor.length > 256) return undefined
  try {
    const decoded = atob(cursor)
    const [position] = decoded.split(':')
    if (btoa(decoded) !== cursor || !/^[1-9]\d*$/.test(position) || decoded !== `${position}:${filter ?? ''}`) {
      return undefined
    }
    const offset = Number(position)
    if (Number.isSafeInteger(offset)) return offset
  } catch {
    return undefined
  }
}

function listSubmissions(submissions: SubmissionDetail[], query: URLSearchParams): FakeResponse {
  const status = query.get('status')
  const requestedLimit = query.get('limit') ?? '20'
  const limit = Number(requestedLimit)
  if ((status !== null && !allowedStatuses.has(status)) || !/^\d+$/.test(requestedLimit) ||
      limit < 1 || limit > 100) return validationError()

  const filtered = status === null ? submissions : submissions.filter((submission) => submission.status === status)
  const cursor = query.get('cursor')
  const offset = cursor === null ? 0 : readCursor(cursor, status)
  if (offset === undefined || (cursor !== null && offset >= filtered.length)) return validationError()

  const nextOffset = offset + limit
  const items = filtered.slice(offset, nextOffset).map(({ consent: _consent, history: _history, ...item }) => item)
  const body: SubmissionPage = {
    items,
    next_cursor: nextOffset < filtered.length ? btoa(`${nextOffset}:${status ?? ''}`) : null,
  }
  return { status: 200, body }
}

export function createFakeBackend({
  now = Date.now,
  sessionTtlMs = 8 * 60 * 60 * 1000,
  submissions = createSubmissions(),
}: FakeBackendOptions = {}): FakeBackend {
  const orderedSubmissions = submissions.toSorted((left, right) =>
    Date.parse(right.created_at) - Date.parse(left.created_at) || right.id.localeCompare(left.id))
  const sessions = new Map<string, Session>()
  const failures: { match: RequestMatch; response: FakeResponse }[] = []
  let failedLogins = 0
  let blockedUntil = 0

  function login(request: FakeRequest, time: number): FakeResponse {
    if (!isSameOrigin(request.headers)) return error(403, 'csrf_failed', 'Запрос отклонён.')
    if (request.headers['content-type']?.split(';', 1)[0].trim().toLowerCase() !== 'application/json' ||
        !isLoginRequest(request.body)) return validationError()
    if (time < blockedUntil) {
      const retryAfter = String(Math.ceil((blockedUntil - time) / 1000))
      return {
        ...error(429, 'rate_limited', 'Слишком много попыток входа.'),
        headers: { 'Retry-After': retryAfter },
      }
    }
    const { username, password } = request.body
    const user = users.get(username as Role)
    if (!user || password !== username) {
      failedLogins += 1
      if (failedLogins === 5) {
        blockedUntil = time + cooldownSeconds * 1000
        failedLogins = 0
      }
      return error(401, 'invalid_credentials', 'Неверный логин или пароль.')
    }

    failedLogins = 0
    if (request.sessionId) sessions.delete(request.sessionId)
    const sessionId = crypto.randomUUID()
    const body: LoginResponse = { user, csrf_token: crypto.randomUUID() }
    sessions.set(sessionId, { loginResponse: body, expiresAt: time + sessionTtlMs })
    return { status: 200, body, session: sessionId }
  }

  function handle(request: FakeRequest): FakeResponse {
    const failure = failures.findIndex(({ match }) => match.method === request.method && match.path === request.path)
    if (failure !== -1) return failures.splice(failure, 1)[0].response

    const time = now()
    if (request.method === 'POST' && request.path === '/auth/login') return login(request, time)

    const isMe = request.method === 'GET' && request.path === '/auth/me'
    const isLogout = request.method === 'POST' && request.path === '/auth/logout'
    const isList = request.method === 'GET' && request.path === '/submissions'
    const detail = request.method === 'GET' && /^\/submissions\/([^/]+)$/.exec(request.path)
    if (!isMe && !isLogout && !isList && !detail) return error(404, 'not_found', 'Ресурс не найден.')

    const { sessionId } = request
    const session = sessionId ? sessions.get(sessionId) : undefined
    if (!sessionId || !session || time >= session.expiresAt) {
      if (sessionId && session) sessions.delete(sessionId)
      return error(401, 'unauthorized', 'Войдите в панель.')
    }
    if (isMe) return { status: 200, body: session.loginResponse }
    if (isLogout) {
      if (request.headers['x-csrf-token'] !== session.loginResponse.csrf_token) {
        return error(403, 'csrf_failed', 'Не удалось подтвердить запрос.')
      }
      sessions.delete(sessionId)
      return { status: 204, session: null }
    }
    if (session.loginResponse.user.role === 'organizer') return error(403, 'forbidden', 'Недостаточно прав.')
    if (isList) return listSubmissions(orderedSubmissions, request.query)
    if (!detail || !uuidPattern.test(detail[1])) return validationError()

    const submission = orderedSubmissions.find(({ id }) => id.toLowerCase() === detail[1].toLowerCase())
    return submission ? { status: 200, body: submission } : error(404, 'not_found', 'Заявка не найдена.')
  }

  return {
    handle,
    failNext(match, response) {
      failures.push({ match, response })
    },
  }
}
