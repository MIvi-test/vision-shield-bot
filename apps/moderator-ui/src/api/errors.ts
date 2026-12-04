export class ApiError extends Error {
  readonly status: number
  readonly code: string
  readonly retryAfterSeconds: number | undefined

  constructor(status: number, code: string, message = '', retryAfterSeconds?: number) {
    super(message)
    this.name = 'ApiError'
    this.status = status
    this.code = code
    this.retryAfterSeconds = retryAfterSeconds
  }
}

const messages = new Map([
  ['invalid_credentials', 'Неверный логин или пароль.'],
  ['unauthorized', 'Сессия истекла. Войдите снова.'],
  ['forbidden', 'Недостаточно прав для этого действия.'],
  ['csrf_failed', 'Не удалось подтвердить запрос. Обновите страницу и повторите.'],
  ['not_found', 'Заявка не найдена.'],
  ['validation_error', 'Запрос отклонён: неверные параметры.'],
  ['internal_error', 'Ошибка сервера. Повторите позже.'],
  ['network_error', 'Нет связи с сервером. Проверьте подключение и повторите.'],
  ['unexpected_response', 'Сервер вернул неожиданный ответ.'],
])

export function errorText(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.code === 'rate_limited') {
      const delay = error.retryAfterSeconds
      return delay === undefined
        ? 'Слишком много попыток. Повторите позже.'
        : `Слишком много попыток. Повторите через ${delay} с.`
    }
    const message = messages.get(error.code) ?? error.message
    if (message) return message
  }
  return 'Не удалось выполнить запрос. Повторите позже.'
}
