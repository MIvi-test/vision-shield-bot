import { screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import { renderApp } from '../test/renderApp'

describe('LoginPage', () => {
  it('sends a visitor to login and restores the requested internal address after sign-in', async () => {
    const path = '/submissions/00000000-0000-4000-8000-000000000001'
    const { user, router } = renderApp(`${path}?view=history#latest`)
    const username = 'moderator'
    await user.type(await screen.findByLabelText('Логин'), username)
    expect(router.state.location.pathname).toBe('/login')
    await user.type(screen.getByLabelText('Пароль'), username)
    await user.click(screen.getByRole('button', { name: 'Войти' }))

    expect(await screen.findByRole('heading', { name: 'Карточка заявки' })).toBeVisible()
    expect(router.state.location).toMatchObject({ pathname: path, search: '?view=history', hash: '#latest' })
  })

  it('shows invalid credentials, preserves username and clears the password', async () => {
    const { user } = renderApp('/login')
    const username = await screen.findByLabelText('Логин')
    const password = screen.getByLabelText('Пароль')
    await user.type(username, 'unknown')
    await user.type(password, 'unknown')
    await user.click(screen.getByRole('button', { name: 'Войти' }))

    expect(await screen.findByRole('alert')).toHaveTextContent('Неверный логин или пароль.')
    expect(username).toHaveValue('unknown')
    expect(password).toHaveValue('')
  })

  it('shows the remaining seconds after too many sign-in attempts', async () => {
    const { backend, user } = renderApp('/login')
    backend.failNext({ method: 'POST', path: '/auth/login' }, {
      status: 429,
      body: { code: 'rate_limited', message: 'Too many attempts' },
      headers: { 'Retry-After': '30' },
    })
    const username = 'moderator'
    await user.type(await screen.findByLabelText('Логин'), username)
    await user.type(screen.getByLabelText('Пароль'), username)
    await user.click(screen.getByRole('button', { name: 'Войти' }))

    expect(await screen.findByRole('alert')).toHaveTextContent('Слишком много попыток. Повторите через 30 с.')
  })

  it('ignores a return address outside the protected routes', async () => {
    const { user, router } = renderApp({ pathname: '/login', state: { from: { pathname: '//example.test' } } })
    const username = 'moderator'
    await user.type(await screen.findByLabelText('Логин'), username)
    await user.type(screen.getByLabelText('Пароль'), username)
    await user.click(screen.getByRole('button', { name: 'Войти' }))

    expect(await screen.findByRole('heading', { name: 'Заявки' })).toBeVisible()
    expect(router.state.location.pathname).toBe('/submissions')
  })

  it('redirects an already signed-in user from /login to submissions', async () => {
    const app = renderApp('/login')
    const username = 'moderator'
    await app.user.type(await screen.findByLabelText('Логин'), username)
    await app.user.type(screen.getByLabelText('Пароль'), username)
    await app.user.click(screen.getByRole('button', { name: 'Войти' }))
    expect(await screen.findByRole('heading', { name: 'Заявки' })).toBeVisible()

    const { router } = app.reload('/login')
    expect(await screen.findByRole('heading', { name: 'Заявки' })).toBeVisible()
    expect(router.state.location.pathname).toBe('/submissions')
  })
})
