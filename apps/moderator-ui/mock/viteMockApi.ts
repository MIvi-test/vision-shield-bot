import type { IncomingMessage, ServerResponse } from 'node:http'
import { setTimeout as delay } from 'node:timers/promises'
import type { Connect, Plugin } from 'vite'
import { createFakeBackend } from './fakeBackend.ts'
import type { FakeResponse } from './fakeBackend.ts'

const sessionCookie = 'session'
const cookieAttributes = 'Path=/; HttpOnly; SameSite=Strict'
const maxBodyBytes = 64 * 1024

function readSession(cookieHeader: string | undefined): string | null {
  const cookie = cookieHeader?.split(';').map((part) => part.trim())
    .find((part) => part.startsWith(`${sessionCookie}=`))
  return cookie?.slice(sessionCookie.length + 1) ?? null
}

async function readJsonBody(req: IncomingMessage): Promise<unknown> {
  const chunks: Buffer[] = []
  let size = 0
  for await (const chunk of req) {
    const buffer = chunk as Buffer
    size += buffer.length
    if (size <= maxBodyBytes) chunks.push(buffer)
  }
  if (size > maxBodyBytes) throw new Error('Request body is too large')
  return size === 0 ? undefined : JSON.parse(Buffer.concat(chunks).toString('utf8'))
}

function send(res: ServerResponse, result: FakeResponse): void {
  res.statusCode = result.status
  res.setHeader('Cache-Control', 'no-store')
  for (const [key, value] of Object.entries(result.headers ?? {})) res.setHeader(key, value)
  if (result.session === null) {
    res.setHeader('Set-Cookie', `${sessionCookie}=; ${cookieAttributes}; Max-Age=0`)
  } else if (result.session !== undefined) {
    res.setHeader('Set-Cookie', `${sessionCookie}=${result.session}; ${cookieAttributes}`)
  }
  if (result.body === undefined) {
    res.end()
  } else {
    res.setHeader('Content-Type', 'application/json')
    res.end(JSON.stringify(result.body))
  }
}

export function mockApi(delayMs: number, sessionTtlMs: number): Plugin {
  const backend = createFakeBackend({ sessionTtlMs })

  async function handle(req: IncomingMessage, res: ServerResponse): Promise<void> {
    // Connect removes the /api mount point from req.url.
    const url = new URL(req.url ?? '/', 'http://localhost')
    const headers: Record<string, string> = {}
    for (const [key, value] of Object.entries(req.headers)) {
      if (typeof value === 'string') headers[key] = value
    }
    let body: unknown
    try {
      body = await readJsonBody(req)
    } catch {
      send(res, { status: 422, body: { code: 'validation_error', message: 'Неверные параметры запроса.' } })
      return
    }

    if (delayMs > 0) await delay(delayMs)
    if (res.destroyed) return
    send(res, backend.handle({
      method: req.method ?? 'GET',
      path: url.pathname,
      query: url.searchParams,
      headers,
      sessionId: readSession(req.headers.cookie),
      body,
    }))
  }

  const middleware: Connect.NextHandleFunction = (req, res, next) => {
    handle(req, res).catch(next)
  }

  return {
    name: 'vsb-panel-mock-backend',
    apply: 'serve',
    configureServer(server) {
      server.middlewares.use('/api', middleware)
    },
    configurePreviewServer(server) {
      server.middlewares.use('/api', middleware)
    },
  }
}
