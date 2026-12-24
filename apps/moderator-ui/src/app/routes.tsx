import { Navigate } from 'react-router'
import type { RouteObject } from 'react-router'
import { LoginPage } from '../auth/LoginPage'
import { RequireAuth } from '../auth/RequireAuth'
import { SubmissionDetailPage } from '../submissions/SubmissionDetailPage'
import { SubmissionsPage } from '../submissions/SubmissionsPage'
import { NotFoundPage } from '../ui/NotFoundPage'

export const routes: RouteObject[] = [
  { path: '/', element: <Navigate to="/submissions" replace /> },
  { path: '/login', element: <LoginPage /> },
  {
    element: <RequireAuth />,
    children: [
      { path: '/submissions', element: <SubmissionsPage /> },
      { path: '/submissions/:submissionId', element: <SubmissionDetailPage /> },
    ],
  },
  { path: '*', element: <NotFoundPage /> },
]
