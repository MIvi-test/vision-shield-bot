interface ErrorMessageProps {
  message: string
  onRetry?: () => void
}

export function ErrorMessage({ message, onRetry }: ErrorMessageProps) {
  return (
    <div className="error-message">
      <p role="alert">{message}</p>
      {onRetry && <button type="button" className="secondary-button" onClick={onRetry}>Повторить</button>}
    </div>
  )
}
