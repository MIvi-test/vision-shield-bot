import { useEffect, useRef, useState } from 'react'

const rejectionReasons = {
  MODERATOR_REJECTED_OFF_TOPIC: 'Не по теме',
  MODERATOR_REJECTED_PROHIBITED: 'Запрещённое содержание',
  MODERATOR_REJECTED_LOW_QUALITY: 'Низкое качество',
  MODERATOR_REJECTED_OTHER: 'Другое',
}

type Reason = keyof typeof rejectionReasons
export type Decision =
  | { decision: 'approve' }
  | { decision: 'reject'; reason: Reason; internal_comment?: string }

interface Props {
  id: string
  busy: boolean
  canDecide: boolean
  onDecision: (decision: Decision) => Promise<void>
  onPreviewError: (signal: AbortSignal) => Promise<void>
}

export function ReviewDecision({ id, busy, canDecide, onDecision, onPreviewError }: Props) {
  const [preview, setPreview] = useState<'loading' | 'ready' | 'failed'>('loading')
  const [attempt, setAttempt] = useState(0)
  const [reason, setReason] = useState<Reason | ''>('')
  const [comment, setComment] = useState('')
  const sessionCheck = useRef<AbortController | null>(null)
  useEffect(() => () => sessionCheck.current?.abort(), [])

  async function previewFailed() {
    sessionCheck.current?.abort()
    const controller = new AbortController()
    sessionCheck.current = controller
    await onPreviewError(controller.signal)
    if (!controller.signal.aborted) setPreview('failed')
  }
  const commentRequired = reason === 'MODERATOR_REJECTED_OTHER'
  const disabled = busy || preview !== 'ready'

  return <div className="review-panel">
    <h3>Превью</h3>
    {preview === 'loading' && <p role="status">Загружаем превью…</p>}
    {preview === 'failed' && <p role="alert">Превью недоступно.</p>}
    {preview === 'failed' && <button type="button" onClick={() => {
      setPreview('loading')
      setAttempt(value => value + 1)
    }}>Повторить загрузку превью</button>}
    {preview !== 'failed' && <img key={attempt} className="submission-preview"
      hidden={preview !== 'ready'} alt="Очищенное фото заявки"
      src={'/api/submissions/' + encodeURIComponent(id) + '/preview'}
      onLoad={() => setPreview('ready')} onError={() => void previewFailed()} />}
    {canDecide && <form onSubmit={event => {
      event.preventDefault()
      const explanation = comment.trim()
      if (disabled || !reason || (commentRequired && !explanation)) return
      void onDecision({
        decision: 'reject',
        reason,
        ...(commentRequired ? { internal_comment: explanation } : {}),
      })
    }}>
      <h3>Решение</h3>
      <button type="button" disabled={disabled}
        onClick={() => void onDecision({ decision: 'approve' })}>Одобрить</button>
      <label>Причина отклонения<select value={reason} disabled={disabled}
        onChange={event => {
          const value = event.target.value
          setReason(Object.hasOwn(rejectionReasons, value) ? value as Reason : '')
          setComment('')
        }}>
        <option value="">Выберите причину</option>
        {Object.entries(rejectionReasons).map(([code, label]) => <option key={code} value={code}>{label}</option>)}
      </select></label>
      {commentRequired && <label>Внутренний комментарий<textarea value={comment}
        disabled={disabled} required maxLength={1000} rows={3}
        onChange={event => setComment(event.target.value)} /></label>}
      <button type="submit" disabled={disabled || !reason || (commentRequired && !comment.trim())}>Отклонить</button>
    </form>}
  </div>
}
