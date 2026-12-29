import { fireEvent, screen, within } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import { createFakeBackend } from '../../mock/fakeBackend'
import { createSubmissions } from '../../mock/fixtures'
import { renderApp } from '../test/renderApp'

async function signIn(app: ReturnType<typeof renderApp>): Promise<void> {
  const username = 'moderator'
  await app.user.type(await screen.findByLabelText('Логин'), username)
  await app.user.type(screen.getByLabelText('Пароль'), username)
  await app.user.click(screen.getByRole('button', { name: 'Войти' }))
}

describe('SubmissionDetailPage', () => {
  it('shows stored fields and history in server order and returns to the current filter', async () => {
    const [submission] = createSubmissions().filter(({ status }) => status === 'approved')
    const history = submission.history.map((entry, index) => ({ ...entry, reason_code: `EVENT_${index}` }))
    const backend = createFakeBackend({ submissions: [{ ...submission, history }] })
    const app = renderApp('/submissions?status=approved', { backend })
    await signIn(app)
    await app.user.click(await screen.findByRole('link', { name: `Заявка ${submission.id}` }))

    expect(await screen.findByText(submission.author_ref)).toBeVisible()
    expect(screen.getByText(submission.campaign_id)).toBeVisible()
    expect(screen.getByText(submission.consent!.rules_version)).toBeVisible()
    const table = screen.getByRole('table', { name: 'История статусов' })
    const rows = within(table).getAllByRole('row').slice(1)
    expect(rows.map((row) => row.querySelector('time')?.dateTime)).toEqual(history.map((entry) => entry.occurred_at))
    for (const [index, row] of rows.entries()) expect(row).toHaveTextContent(`EVENT_${index}`)

    await app.user.click(screen.getByRole('link', { name: 'К списку заявок' }))
    expect(await screen.findByRole('table', { name: 'Заявки' })).toBeVisible()
    expect(app.router.state.location.search).toBe('?status=approved')
  })

  it('returns to login when a preview error reveals an expired session', async () => {
    const [submission] = createSubmissions().filter(({ status }) => status === 'review_required')
    let now = 0
    const backend = createFakeBackend({ submissions: [submission], now: () => now, sessionTtlMs: 1000 })
    await signIn(renderApp(`/submissions/${submission.id}`, { backend }))
    const preview = await screen.findByAltText('Очищенное фото заявки')
    now = 1001
    fireEvent.error(preview)
    expect(await screen.findByText('Сессия истекла. Войдите снова.')).toBeVisible()
    expect(screen.getByRole('button', { name: 'Войти' })).toBeVisible()
  })

  it('indicates that consent has not been given', async () => {
    const [submission] = createSubmissions()
    await signIn(renderApp(`/submissions/${submission.id}`))
    expect(await screen.findByText('Согласие не получено')).toBeVisible()
  })

  it('offers the list when the submission does not exist', async () => {
    await signIn(renderApp('/submissions/ffffffff-ffff-4fff-8fff-ffffffffffff'))
    expect(await screen.findByRole('alert')).toHaveTextContent('Заявка не найдена.')
    expect(screen.getByRole('link', { name: 'К списку заявок' })).toHaveAttribute('href', '/submissions')
  })

  it.each([
    ['broken%2Fidentifier', '/api/submissions/broken%2Fidentifier'],
    ['%2e%2e', undefined],
  ])('does not navigate outside the submissions endpoint for %s', async (segment, expected) => {
    const app = renderApp(`/submissions/${segment}`)
    await signIn(app)
    expect(await screen.findByRole('alert')).toBeVisible()
    const dataRequests = app.fetch.mock.calls.map(([url]) => url).filter((url) => !url.startsWith('/api/auth/'))
    expect([...new Set(dataRequests)]).toEqual(expected ? [expected] : [])
  })
})
