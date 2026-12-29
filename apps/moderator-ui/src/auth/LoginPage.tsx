import { useQueryClient } from '@tanstack/react-query'
import { useState } from 'react'
import type { FormEvent } from 'react'
import { Navigate, useLocation } from 'react-router'
import { login } from '../api/auth'
import { errorText } from '../api/errors'
import { ErrorMessage } from '../ui/ErrorMessage'
import { Loading } from '../ui/Loading'
import { getSessionNotice, setSessionNotice } from './sessionNotice'
import type { SessionNotice } from './sessionNotice'
import { sessionKey, useSession } from './useSession'
import styles from './LoginPage.module.css'

const noticeText: Record<SessionNotice, string> = {
  expired: 'Сессия истекла. Войдите снова.',
  logged_out: 'Вы вышли из панели',
}

function returnTo(state: unknown) {
  if (state && typeof state === 'object' && 'from' in state) {
    const from = state.from
    if (from && typeof from === 'object' && 'pathname' in from && typeof from.pathname === 'string' &&
        /^\/submissions(?:\/[^/\\\s?#]+)?\/?$/.test(from.pathname)) {
      const search = 'search' in from && typeof from.search === 'string' && from.search.startsWith('?') ? from.search : ''
      const hash = 'hash' in from && typeof from.hash === 'string' && from.hash.startsWith('#') ? from.hash : ''
      return { pathname: from.pathname, search, hash }
    }
  }
  return '/submissions'
}

export function LoginPage() {
  const session = useSession()
  const client = useQueryClient()
  const location = useLocation()
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [message, setMessage] = useState('')
  const [isSubmitting, setIsSubmitting] = useState(false)
  const notice = getSessionNotice()

  async function submit(event: FormEvent<HTMLFormElement>): Promise<void> {
    event.preventDefault()
    if (isSubmitting) return
    setPassword('')
    setMessage('')
    setSessionNotice(undefined)
    setIsSubmitting(true)
    try {
      await client.cancelQueries({ queryKey: sessionKey, exact: true })
      const user = await login({ username, password })
      client.setQueryData(sessionKey, user)
    } catch (error) {
      setMessage(errorText(error))
    } finally {
      setIsSubmitting(false)
    }
  }

  if (session.data) return <Navigate to={returnTo(location.state)} replace />
  if (session.isPending) return <main className="page-content"><Loading /></main>

  return (
    <main className={styles.page}>
      <section className={styles.card} aria-labelledby="login-title">
        <h1 id="login-title">Вход в панель модератора</h1>
        {notice && <p className={styles.notice} role="status">{noticeText[notice]}</p>}
        {message && <ErrorMessage message={message} />}
        <form className={styles.form} onSubmit={(event) => { void submit(event) }}>
          <label>
            Логин
            <input name="username" autoComplete="username" required maxLength={64}
              value={username} disabled={isSubmitting} onChange={(event) => setUsername(event.target.value)} />
          </label>
          <label>
            Пароль
            <input name="password" type="password" autoComplete="current-password" required maxLength={256}
              value={password} disabled={isSubmitting} onChange={(event) => setPassword(event.target.value)} />
          </label>
          <button type="submit" disabled={isSubmitting}>{isSubmitting ? 'Входим…' : 'Войти'}</button>
        </form>
      </section>
    </main>
  )
}
