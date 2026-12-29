import { MutationCache, QueryCache, QueryClient } from '@tanstack/react-query'
import { ApiError } from '../api/errors'
import type { CurrentUser } from '../api/types'
import { endSession, sessionKey } from '../auth/useSession'

export function createPanelQueryClient({ retry = true } = {}): QueryClient {
  function onError(error: Error): void {
    if (error instanceof ApiError && error.status === 401 && error.code === 'unauthorized' &&
        client.getQueryData<CurrentUser | null>(sessionKey) !== null) {
      endSession(client, 'expired')
    }
  }

  const client = new QueryClient({
    queryCache: new QueryCache({ onError }),
    mutationCache: new MutationCache({ onError }),
    defaultOptions: {
      queries: {
        retry: (failureCount, error) => retry && failureCount < 2 && error instanceof ApiError &&
          (error.code === 'network_error' || (error.status >= 500 && error.status < 600)),
      },
      mutations: { retry: false },
    },
  })
  return client
}
