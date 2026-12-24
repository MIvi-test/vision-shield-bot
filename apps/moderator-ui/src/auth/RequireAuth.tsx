import { useMutation, useQueryClient } from '@tanstack/react-query'
import { Navigate, Outlet, useLocation } from 'react-router'
import { logout } from '../api/auth'
import { ApiError, errorText } from '../api/errors'
import type { Role } from '../api/types'
import { AppLayout } from '../ui/AppLayout'
import { ErrorMessage } from '../ui/ErrorMessage'
import { Loading } from '../ui/Loading'
import { endSession, useSession } from './useSession'

const roleLabels: Record<Role, string> = {
  moderator: 'Модератор',
  admin: 'Администратор',
  organizer: 'Организатор',
}

export function RequireAuth() {
  const session = useSession()
  const client = useQueryClient()
  const location = useLocation()
  const signOut = useMutation({
    async mutationFn() {
      try {
        await logout()
      } catch (error) {
        if (!(error instanceof ApiError) || error.status !== 401) throw error
      }
    },
    onSuccess: () => endSession(client, 'logged_out'),
  })

  if (session.isPending) return <main className="page-content"><Loading /></main>
  if (session.isError) {
    return (
      <main className="page-content">
        <ErrorMessage message={errorText(session.error)} onRetry={() => { void session.refetch() }} />
      </main>
    )
  }
  const user = session.data
  if (!user) {
    const { pathname, search, hash } = location
    return <Navigate to="/login" replace state={{ from: { pathname, search, hash } }} />
  }

  return (
    <AppLayout
      username={user.username}
      roleLabel={roleLabels[user.role]}
      isSigningOut={signOut.isPending}
      signOutFailed={signOut.isError}
      onSignOut={() => signOut.mutate()}
    >
      {user.role === 'moderator' || user.role === 'admin'
        ? <Outlet />
        : <h1>Для вашей роли в панели пока нет разделов</h1>}
    </AppLayout>
  )
}
