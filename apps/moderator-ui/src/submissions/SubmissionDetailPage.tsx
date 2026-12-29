import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useState } from 'react'
import { apiRequest } from '../api/http'
import { endSession } from '../auth/useSession'
import { ReviewDecision } from '../ReviewDecision'
import type { Decision } from '../ReviewDecision'
import { Link, useLocation, useParams } from 'react-router'
import { ApiError, errorText } from '../api/errors'
import { getSubmission } from '../api/submissions'
import type { HistoryEntry } from '../api/types'
import { ErrorMessage } from '../ui/ErrorMessage'
import { formatDate } from '../ui/formatDate'
import { Loading } from '../ui/Loading'
import { StatusBadge } from './StatusBadge'
import styles from './SubmissionDetailPage.module.css'

const actorLabels: Record<HistoryEntry['actor'], string> = {
  system: 'Система',
  user: 'Автор',
  moderator: 'Модератор',
}

export function SubmissionDetailPage() {
  const { submissionId = '' } = useParams()
  const { search } = useLocation()
  const client = useQueryClient()
  const [notice, setNotice] = useState('')
  const [decisionError, setDecisionError] = useState('')
  const submission = useQuery({
    queryKey: ['submission', submissionId],
    queryFn: ({ signal }) => getSubmission(submissionId, signal),
    refetchOnWindowFocus: false,
  })
  const decision = useMutation({
    mutationFn: (body: Decision & { version: number }) =>
      apiRequest(`/submissions/${encodeURIComponent(submissionId)}/decision`, { method: 'POST', body }),
  })
  const detail = submission.data

  async function checkPreviewSession(signal: AbortSignal) {
    try {
      await apiRequest('/auth/me', { signal })
    } catch (error) {
      if (!signal.aborted && error instanceof ApiError && error.status === 401) endSession(client, 'expired')
    }
  }

  async function submitDecision(value: Decision) {
    if (!detail || decision.isPending || submission.isFetching || submission.isError) return
    setNotice('')
    setDecisionError('')
    try {
      await decision.mutateAsync({ ...value, version: detail.version })
      setNotice('Решение сохранено.')
    } catch (error) {
      if (!(error instanceof ApiError && error.status === 409)) {
        setDecisionError(errorText(error))
        return
      }
      setNotice(error.code === 'version_conflict'
        ? 'Заявка изменилась. Проверьте обновлённую карточку перед новым решением.'
        : 'Решение для этой заявки больше недоступно.')
    }
    await Promise.all([
      submission.refetch(),
      client.invalidateQueries({ queryKey: ['submissions'] }),
    ])
  }

  const missing = submission.error instanceof ApiError && submission.error.status === 404

  return (
    <section aria-labelledby="submission-heading">
      <Link to={{ pathname: '/submissions', search }}>К списку заявок</Link>
      <h1 id="submission-heading" className={styles.heading}>Карточка заявки</h1>
      {submission.isPending && <Loading />}
      {missing && <p role="alert">Заявка не найдена.</p>}
      {submission.isError && !missing && (
        <ErrorMessage message={errorText(submission.error)} onRetry={() => { void submission.refetch() }} />
      )}
      {detail && !missing && (
        <>
          <dl className={styles.fields} aria-label="Данные заявки">
            <dt>ID</dt><dd>{detail.id}</dd>
            <dt>Автор</dt><dd>{detail.author_ref}</dd>
            <dt>Кампания</dt><dd>{detail.campaign_id}</dd>
            <dt>Статус</dt><dd><StatusBadge status={detail.status} /></dd>
            <dt>Версия</dt><dd>{detail.version}</dd>
            <dt>Создана</dt><dd><time dateTime={detail.created_at}>{formatDate(detail.created_at)}</time></dd>
            <dt>Обновлена</dt><dd><time dateTime={detail.updated_at}>{formatDate(detail.updated_at)}</time></dd>
          </dl>

          <h2>Согласие</h2>
          {detail.consent ? (
            <dl className={styles.fields} aria-label="Согласие">
              <dt>Версия правил</dt><dd>{detail.consent.rules_version}</dd>
              <dt>Принято</dt><dd><time dateTime={detail.consent.accepted_at}>{formatDate(detail.consent.accepted_at)}</time></dd>
            </dl>
          ) : <p>Согласие не получено</p>}

          {notice && <p role="status">{notice}</p>}
          {decisionError && <p role="alert">{decisionError}</p>}
          {(detail.status === 'review_required' || detail.status === 'approved' ||
            detail.history.some(entry => entry.to_status === 'review_required')) && (
            <ReviewDecision key={`${detail.id}:${detail.version}`} id={detail.id}
              busy={decision.isPending || submission.isFetching || submission.isError}
              canDecide={detail.status === 'review_required'}
              onDecision={submitDecision} onPreviewError={checkPreviewSession} />
          )}
          <h2 id="history-heading">История статусов</h2>
          {detail.history.length === 0 ? <p>История пока пуста</p> : (
            <div className={styles.historyFrame} role="region" aria-labelledby="history-heading" tabIndex={0}>
              <table className={styles.history} aria-labelledby="history-heading">
                <thead>
                  <tr>
                    <th scope="col">Время</th>
                    <th scope="col">Было</th>
                    <th scope="col">Стало</th>
                    <th scope="col">Причина</th>
                    <th scope="col">Кто изменил</th>
                  </tr>
                </thead>
                <tbody>
                  {detail.history.map((entry) => (
                    <tr key={entry.id}>
                      <td><time dateTime={entry.occurred_at}>{formatDate(entry.occurred_at)}</time></td>
                      <td>{entry.from_status ? <StatusBadge status={entry.from_status} /> : 'Создание'}</td>
                      <td><StatusBadge status={entry.to_status} /></td>
                      <td>{entry.reason_code ?? '—'}</td>
                      <td>{Object.hasOwn(actorLabels, entry.actor) ? actorLabels[entry.actor] : entry.actor}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </>
      )}
    </section>
  )
}
