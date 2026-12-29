import { QueryClientProvider } from '@tanstack/react-query'
import { createBrowserRouter, RouterProvider } from 'react-router'
import { createPanelQueryClient } from './queryClient'
import { routes } from './routes'

const client = createPanelQueryClient()
const router = createBrowserRouter(routes)

export default function App() {
  return <QueryClientProvider client={client}><RouterProvider router={router} /></QueryClientProvider>
}
