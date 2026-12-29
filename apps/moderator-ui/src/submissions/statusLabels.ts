import type { SubmissionStatus } from '../api/types'

export const statusLabels = {
  awaiting_consent: 'Ждёт согласия',
  validating: 'Проверка файла',
  processing_failed: 'Технический сбой обработки',
  moderating: 'Автопроверка',
  review_required: 'Нужна проверка',
  approved: 'Одобрена',
  rejected: 'Отклонена',
} satisfies Record<SubmissionStatus, string>

export function isSubmissionStatus(value: string | null): value is SubmissionStatus {
  return value !== null && Object.hasOwn(statusLabels, value)
}
