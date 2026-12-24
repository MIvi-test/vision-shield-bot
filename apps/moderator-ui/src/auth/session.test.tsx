import { act, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import { getCsrfToken } from '../api/csrf'
import { listSubmissions } from '../api/submissions'
import { renderApp } from '../test/renderApp'
import { sessionKey } from './useSession'

async function signIn(app: ReturnType<typeof renderApp>, username = 'moderator') {
  await app.user.type(await screen.findByLabelText('Логин'), username)
  await app.user.type(screen.getByLabelText('Пароль'), username)
  await app.user.click(screen.getByRole('button', { name: 'Войти' }))
  await screen.findByRole('button', { name: 'Выйти' })
}

describe('panel session', () => {
  it('restores a session through /auth/me after a reload', async () => {
    const app = renderApp()
    await signIn(app)
    expect(await screen.findByRole('heading', { name: 'Заявки' })).toBeVisible()
    const token = getCsrfToken()
    app.fetch.mockClear()

    app.reload()
    expect(await screen.findByRole('heading', { name: 'Заявки' })).toBeVisible()
    expect(app.fetch).toHaveBeenCalledWith('/api/auth/me', expect.objectContaining({ method: 'GET' }))
    expect(getCsrfToken()).toBe(token)
  })

  it.each([204, 401])('clears private cache and shows the logout notice after %s', async (status) => {
    const app = renderApp()
    await signIn(app)
    app.client.setQueryData(['submissions'], { items: [] })
    if (status === 401) {
      app.backend.failNext({ path: '/auth/logout', method: 'POST' }, {
        status, body: { code: 'unauthorized', message: 'Session expired' },
      })
    }
    await app.user.click(screen.getByRole('button', { name: 'Выйти' }))

    expect(await screen.findByText('Вы вышли из панели')).toBeVisible()
    expect(app.router.state.location.pathname).toBe('/login')
    expect(app.client.getQueryData(sessionKey)).toBeNull()
    expect(app.client.getQueryData(['submissions'])).toBeUndefined()
    expect(getCsrfToken()).toBeUndefined()
  })

  it('keeps the active session and lets the user retry a failed logout', async () => {
    const app = renderApp()
    await signIn(app)
    app.backend.failNext({ path: '/auth/logout', method: 'POST' }, {
      status: 500, body: { code: 'internal_error', message: 'Server unavailable' },
    })
    await app.user.click(screen.getByRole('button', { name: 'Выйти' }))

    expect(await screen.findByRole('alert')).toHaveTextContent('Не удалось завершить сессию. Повторите выход.')
    expect(app.router.state.location.pathname).toBe('/submissions')
    expect(getCsrfToken()).toBeTruthy()
    await app.user.click(screen.getByRole('button', { name: 'Выйти' }))
    expect(await screen.findByText('Вы вышли из панели')).toBeVisible()
  })

  it('shows the organizer notice and still lets the organizer sign out', async () => {
    const app = renderApp()
    await signIn(app, 'organizer')
    expect(screen.getByRole('heading', { name: 'Для вашей роли в панели пока нет разделов' })).toBeVisible()
    expect(screen.queryByRole('heading', { name: 'Заявки' })).toBeNull()
    await app.user.click(screen.getByRole('button', { name: 'Выйти' }))
    expect(await screen.findByText('Вы вышли из панели')).toBeVisible()
  })

  it('shows a session network error on the protected route and retries on request', async () => {
    let networkDown = true
    const app = renderApp('/submissions', {
      configureFetch(fetch) {
        const respond = fetch.getMockImplementation()!
        fetch.mockImplementation((...args) => networkDown
          ? Promise.reject(new TypeError('Network unavailable'))
          : respond(...args))
      },
    })
    expect(await screen.findByRole('alert')).toHaveTextContent('Нет связи с сервером.')
    expect(screen.queryByLabelText('Логин')).toBeNull()
    networkDown = false
    await app.user.click(screen.getByRole('button', { name: 'Повторить' }))
    expect(await screen.findByLabelText('Логин')).toBeVisible()
  })

  it('globally clears the token and cached data when an authenticated request returns 401', async () => {
    const app = renderApp()
    await signIn(app)
    app.client.setQueryData(['detail'], { id: 'example' })
    app.backend.failNext({ path: '/submissions', method: 'GET' }, {
      status: 401, body: { code: 'unauthorized', message: 'Session expired' },
    })
    await act(async () => {
      await expect(app.client.fetchQuery({ queryKey: ['submissions'], queryFn: () => listSubmissions() }))
        .rejects.toMatchObject({ status: 401 })
    })

    expect(await screen.findByText('Сессия истекла. Войдите снова.')).toBeVisible()
    expect(app.router.state.location.pathname).toBe('/login')
    expect(getCsrfToken()).toBeUndefined()
    expect(app.client.getQueryData(['detail'])).toBeUndefined()
  })
})
