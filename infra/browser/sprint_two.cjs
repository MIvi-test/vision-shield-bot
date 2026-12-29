// Disposable synthetic account and photo. No session data or traces are saved.
const assert = require('node:assert/strict')
const { chromium } = require('playwright')

;(async () => {
  const browser = await chromium.launch({ headless: true })
  const context = await browser.newContext()
  try {
    const first = await context.newPage()
    const errors = []
    first.on('pageerror', error => errors.push(error.message))
    await first.goto(process.env.PANEL_URL)
    await first.getByLabel('Логин', { exact: true }).fill('s2-moderator')
    await first.getByLabel('Пароль', { exact: true }).fill(process.env.PANEL_PASSWORD)
    const login = first.waitForResponse(response => new URL(response.url()).pathname === '/api/auth/login')
    await first.getByRole('button', { name: 'Войти', exact: true }).click()
    assert.equal((await login).status(), 200, 'Browser login failed')
    await first.getByRole('table').waitFor()
    await first.getByRole('combobox').selectOption('review_required')
    const stale = await context.newPage()
    stale.on('pageerror', error => errors.push(error.message))
    await stale.goto(process.env.PANEL_URL)
    await stale.getByRole('table').waitFor()
    await stale.getByRole('combobox').selectOption('review_required')
    const expired = await context.newPage()
    expired.on('pageerror', error => errors.push(error.message))
    await expired.goto(process.env.PANEL_URL)
    await expired.getByRole('table').waitFor()
    await expired.getByRole('combobox').selectOption('review_required')
    await expired.route('**/api/submissions/*/preview', route => route.fulfill({ status: 401 }))
    await expired.route('**/api/auth/me', route => route.fulfill({
      status: 401, json: { code: 'unauthorized' },
    }))
    await expired.locator('tbody').getByRole('link').click()
    await expired.getByText('Сессия истекла. Войдите снова.', { exact: true }).waitFor()
    await expired.getByRole('button', { name: 'Войти', exact: true }).waitFor()
    await expired.close()
    await first.route('**/api/submissions/*/preview', route => route.fulfill({ status: 404 }), { times: 1 })
    for (const page of [first, stale]) {
      await page.locator('tbody').getByRole('link').click()
      if (page === first) {
        await page.getByText('Превью недоступно.', { exact: true }).waitFor()
        await page.getByRole('button', { name: 'Повторить загрузку превью' }).click()
      }
      const photo = page.getByRole('img', { name: 'Очищенное фото заявки' })
      await photo.waitFor()
      assert.equal(await photo.evaluate(image => image.naturalWidth > 0), true)
      await page.getByLabel('Причина отклонения').selectOption('MODERATOR_REJECTED_OTHER')
      const reject = page.getByRole('button', { name: 'Отклонить', exact: true })
      assert.equal(await reject.isDisabled(), true)
      await page.getByLabel('Внутренний комментарий').fill('Синтетическое примечание')
      assert.equal(await reject.isEnabled(), true)
    }
    if (process.argv.includes('--reject')) {
      await first.getByRole('button', { name: 'Отклонить', exact: true }).click()
      await first.getByText('Решение сохранено.', { exact: true }).waitFor()
      const card = first.getByRole('region', { name: 'Карточка заявки' })
      await card.getByRole('definition').filter({ hasText: 'Отклонена' }).waitFor()
      assert.equal(await card.getByRole('button', { name: 'Одобрить', exact: true }).count(), 0)
      assert.deepEqual(errors, [])
      console.log('PASS: Caddy, real JPEG preview and manual rejection with explanation')
      return
    }
    await first.getByRole('button', { name: 'Одобрить', exact: true }).click()
    await first.getByText('Решение сохранено.', { exact: true }).waitFor()
    await first.getByRole('link', { name: 'К списку заявок' }).click()
    await first.getByText('Нет заявок с таким статусом', { exact: true }).waitFor()
    await stale.getByRole('button', { name: 'Одобрить', exact: true }).click()
    await stale.getByText('Заявка изменилась. Проверьте обновлённую карточку перед новым решением.', { exact: true }).waitFor()
    const card = stale.getByRole('region', { name: 'Карточка заявки' })
    await card.getByRole('definition').filter({ hasText: 'Одобрена' }).waitFor()
    assert.equal(await card.getByRole('button', { name: 'Одобрить', exact: true }).count(), 0)
    assert.deepEqual(errors, [])
    console.log('PASS: Caddy, real JPEG preview, decision validation, approval and stale version')
  } finally {
    await context.close()
    await browser.close()
  }
})().catch(error => { console.error(error); process.exitCode = 1 })
