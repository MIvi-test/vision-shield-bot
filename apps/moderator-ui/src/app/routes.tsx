import { Navigate } from 'react-router'
import type { RouteObject } from 'react-router'
import { LoginPage } from '../auth/LoginPage'
import { RequireAuth } from '../auth/RequireAuth'
import { NotFoundPage } from '../ui/NotFoundPage'

export const routes: RouteObject[] = [
  { path: '/', element: <Navigate to="/submissions" replace /> },
  { path: '/login', element: <LoginPage /> },
  {
    element: <RequireAuth />,
    children: [
      {
        path: '/submissions',
        element: <><h1>Заявки</h1><p>Список появится на следующем этапе</p></>,
      },
      {
        path: '/submissions/:submissionId',
        element: <><h1>Карточка заявки</h1><p>Карточка появится на следующем этапе</p></>,
      },
    ],
  },
  { path: '*', element: <NotFoundPage /> },
]
