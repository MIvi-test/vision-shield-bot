import { QueryClientProvider } from '@tanstack/react-query'
import { render } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { StrictMode } from 'react'
import { createMemoryRouter, RouterProvider } from 'react-router'
import type { Location } from 'react-router'
import { createFakeBackend } from '../../mock/fakeBackend'
import { createPanelQueryClient } from '../app/queryClient'
import { routes } from '../app/routes'
import { clearCsrfToken } from '../api/csrf'
import { installFakeFetch } from './fakeFetch'

export function renderApp(
  entry: string | Partial<Location> = '/submissions',
  { backend = createFakeBackend(), configureFetch }: {
    backend?: ReturnType<typeof createFakeBackend>
    configureFetch?: (fetch: ReturnType<typeof installFakeFetch>) => void
  } = {},
) {
  const fetch = installFakeFetch(backend)
  configureFetch?.(fetch)

  function mount(initialEntry: string | Partial<Location>) {
    const client = createPanelQueryClient({ retry: false })
    const router = createMemoryRouter(routes, { initialEntries: [initialEntry] })
    const view = render(
      <StrictMode>
        <QueryClientProvider client={client}><RouterProvider router={router} /></QueryClientProvider>
      </StrictMode>,
    )
    return { client, router, view }
  }

  const { client, router, view } = mount(entry)
  return {
    backend, fetch, client, router, user: userEvent.setup(),
    reload(initialEntry: string | Partial<Location> = router.state.location) {
      view.unmount()
      router.dispose()
      client.clear()
      clearCsrfToken()
      return mount(initialEntry)
    },
  }
}
