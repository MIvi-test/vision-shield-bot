import { useQuery } from '@tanstack/react-query'
import type { QueryClient } from '@tanstack/react-query'
import { fetchSession } from '../api/auth'
import { clearCsrfToken } from '../api/csrf'
import { setSessionNotice } from './sessionNotice'
import type { SessionNotice } from './sessionNotice'

export const sessionKey = ['session'] as const

export function useSession() {
  return useQuery({
    queryKey: sessionKey,
    queryFn: ({ signal }) => fetchSession(signal),
    staleTime: Infinity,
    retry: false,
  })
}

export function endSession(client: QueryClient, reason: SessionNotice): void {
  void client.cancelQueries()
  clearCsrfToken()
  setSessionNotice(reason)
  client.setQueryData(sessionKey, null)
  client.removeQueries({ predicate: (query) => query.queryKey[0] !== sessionKey[0] || query.queryKey.length !== 1 })
  client.getMutationCache().clear()
}
