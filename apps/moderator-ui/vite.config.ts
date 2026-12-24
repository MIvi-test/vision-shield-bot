import react from '@vitejs/plugin-react'
import { loadEnv } from 'vite'
import { defineConfig } from 'vitest/config'
import { mockApi } from './mock/viteMockApi.ts'

const securityHeaders = {
  'Content-Security-Policy': [
    "default-src 'self'",
    "script-src 'self'",
    "style-src 'self'",
    "img-src 'self' data:",
    "connect-src 'self'",
    "base-uri 'self'",
    "form-action 'self'",
    "frame-ancestors 'none'",
    "object-src 'none'",
  ].join('; '),
  'X-Content-Type-Options': 'nosniff',
  'Referrer-Policy': 'same-origin',
}

function readInteger(value: string | undefined, fallback: number, min: number, max: number): number {
  if (!value || !/^\d+$/.test(value)) return fallback
  const parsed = Number(value)
  return parsed >= min && parsed <= max ? parsed : fallback
}

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), 'PANEL_')
  const apiTarget = env.PANEL_API_TARGET
  const proxy = apiTarget ? { '/api': { target: apiTarget } } : undefined
  const delayMs = readInteger(env.PANEL_MOCK_DELAY_MS, 300, 0, 2_147_483_647)
  const sessionSeconds = readInteger(env.PANEL_MOCK_SESSION_SECONDS, 28_800, 1, 2_147_483_647)

  return {
    plugins: [react(), ...(apiTarget ? [] : [mockApi(delayMs, sessionSeconds * 1000)])],
    server: { host: '127.0.0.1', port: 5173, strictPort: true, proxy },
    preview: { host: '127.0.0.1', port: 4173, strictPort: true, proxy, headers: securityHeaders },
    build: { sourcemap: false },
    test: {
      environment: 'jsdom',
      setupFiles: ['./src/test/setup.ts'],
      restoreMocks: true,
      unstubGlobals: true,
    },
  }
})
