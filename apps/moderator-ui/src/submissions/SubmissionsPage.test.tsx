import { screen, waitFor, within } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import { createFakeBackend } from '../../mock/fakeBackend'
import { createSubmissions } from '../../mock/fixtures'
import type { SubmissionStatus } from '../api/types'
import { renderApp } from '../test/renderApp'

const listRequest = { method: 'GET', path: '/submissions' }
const unavailable = { status: 500, body: { code: 'internal_error', message: 'Server unavailable' } }

async function signIn(app: ReturnType<typeof renderApp>): Promise<void> {
  const username = 'moderator'
  await app.user.type(await screen.findByLabelText('Логин'), username)
  await app.user.type(screen.getByLabelText('Пароль'), username)
  await app.user.click(screen.getByRole('button', { name: 'Войти' }))
}

function submissionRows(): HTMLElement[] {
  return within(screen.getByRole('table')).getAllByRole('row').slice(1)
}

describe('SubmissionsPage', () => {
  it('displays the first 20 submissions newest first with timestamp and detail links', async () => {
    await signIn(renderApp())
    await screen.findByRole('table')
    const expected = createSubmissions().reverse().slice(0, 20)
    const rows = submissionRows()
    expect(rows.map((row) => within(row).getByRole('link').getAttribute('title')))
      .toEqual(expected.map(({ id }) => id))
    const first = expected[0]
    expect(rows[0].querySelector('time')).toHaveAttribute('datetime', first.created_at)
    const link = within(rows[0]).getByRole('link', { name: `Заявка ${first.id}` })
    expect(link).toHaveAttribute('href', `/submissions/${first.id}`)
    expect(link).toHaveTextContent(first.id.slice(0, 8))
  })

  it('appends pages and removes the button after the last page', async () => {
    const app = renderApp()
    await signIn(app)
    await app.user.click(await screen.findByRole('button', { name: 'Показать ещё' }))
    await waitFor(() => expect(submissionRows()).toHaveLength(40))
    await app.user.click(screen.getByRole('button', { name: 'Показать ещё' }))
    await waitFor(() => expect(submissionRows()).toHaveLength(45))
    expect(screen.queryByRole('button', { name: 'Показать ещё' })).toBeNull()
  })

  it('writes the filter to the address and starts the new filter without a cursor', async () => {
    const app = renderApp('/submissions?view=list')
    await signIn(app)
    await app.user.click(await screen.findByRole('button', { name: 'Показать ещё' }))
    await waitFor(() => expect(submissionRows()).toHaveLength(40))
    await app.user.selectOptions(screen.getByRole('combobox', { name: 'Статус' }), 'approved')

    await waitFor(() => expect(submissionRows()).toHaveLength(7))
    expect(screen.getAllByRole('cell', { name: 'Одобрена' })).toHaveLength(7)
    expect(app.router.state.location.search).toBe('?view=list&status=approved')
    expect(app.fetch).toHaveBeenLastCalledWith('/api/submissions?status=approved', expect.anything())
  })

  it('opens a filtered URL directly', async () => {
    await signIn(renderApp('/submissions?status=review_required'))
    expect(await screen.findAllByRole('cell', { name: 'Нужна проверка' })).toHaveLength(7)
    expect(screen.getByRole('combobox', { name: 'Статус' })).toHaveValue('review_required')
    expect(submissionRows()).toHaveLength(7)
  })

  it('ignores a status outside the filter options', async () => {
    const app = renderApp('/submissions?status=toString')
    await signIn(app)
    await screen.findByRole('table')
    expect(screen.getByRole('combobox', { name: 'Статус' })).toHaveValue('')
    expect(submissionRows()).toHaveLength(20)
    expect(app.fetch).toHaveBeenLastCalledWith('/api/submissions', expect.anything())
  })

  it.each([
    ['/submissions', 'Заявок нет'],
    ['/submissions?status=approved', 'Нет заявок с таким статусом'],
  ])('shows the corresponding empty message for %s', async (entry, message) => {
    const backend = createFakeBackend({ submissions: [] })
    await signIn(renderApp(entry, { backend }))
    expect(await screen.findByText(message)).toBeVisible()
    expect(screen.queryByRole('table')).toBeNull()
  })

  it('shows a first-page error and reloads the table when asked to retry', async () => {
    let serverUnavailable = true
    const app = renderApp('/submissions', {
      configureFetch(fetch) {
        const respond = fetch.getMockImplementation()!
        fetch.mockImplementation(async (path, init) => serverUnavailable && path === '/api/submissions'
          ? Response.json(unavailable.body, { status: unavailable.status })
          : respond(path, init))
      },
    })
    await signIn(app)
    expect(await screen.findByRole('alert')).toHaveTextContent('Ошибка сервера. Повторите позже.')
    expect(screen.queryByRole('table')).toBeNull()

    serverUnavailable = false
    await app.user.click(screen.getByRole('button', { name: 'Повторить' }))
    await screen.findByRole('table')
    expect(submissionRows()).toHaveLength(20)
  })

  it('keeps already-loaded rows when the next page fails and can retry the same cursor', async () => {
    const app = renderApp()
    await signIn(app)
    const more = await screen.findByRole('button', { name: 'Показать ещё' })
    app.backend.failNext(listRequest, unavailable)
    await app.user.click(more)

    expect(await screen.findByRole('alert')).toHaveTextContent('Не удалось загрузить следующую страницу.')
    expect(submissionRows()).toHaveLength(20)
    const failedRequest = app.fetch.mock.lastCall?.[0]
    expect(new URL(failedRequest!, 'http://localhost').searchParams.has('cursor')).toBe(true)
    await app.user.click(screen.getByRole('button', { name: 'Повторить' }))
    await waitFor(() => expect(submissionRows()).toHaveLength(40))
    expect(app.fetch.mock.lastCall?.[0]).toBe(failedRequest)
  })

  it('renders unknown server statuses and HTML-shaped author data as text', async () => {
    const [submission] = createSubmissions()
    const author = '<img src="local-test.png">'
    const backend = createFakeBackend({
      submissions: [{ ...submission, status: 'new_status' as SubmissionStatus, author_ref: author }],
    })
    await signIn(renderApp('/submissions', { backend }))
    expect(await screen.findByRole('cell', { name: 'new_status' })).toBeVisible()
    const authorCell = screen.getByRole('cell', { name: author })
    expect(authorCell).toHaveTextContent(author)
    expect(screen.getByRole('table').querySelector('img')).toBeNull()
  })

  it('returns to login when refreshing after the session expires', async () => {
    let time = Date.UTC(2026, 10, 3)
    const backend = createFakeBackend({ now: () => time, sessionTtlMs: 30_000 })
    const app = renderApp('/submissions?status=approved', { backend })
    await signIn(app)
    await screen.findByRole('table')
    time += 30_000
    await app.user.click(screen.getByRole('button', { name: 'Обновить' }))

    expect(await screen.findByText('Сессия истекла. Войдите снова.')).toBeVisible()
    expect(app.router.state.location.pathname).toBe('/login')
    expect(app.client.getQueryData(['submissions', { status: 'approved' }])).toBeUndefined()
  })
})
