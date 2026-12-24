import { useInfiniteQuery } from '@tanstack/react-query'
import { Link, useSearchParams } from 'react-router'
import { errorText } from '../api/errors'
import { listSubmissions } from '../api/submissions'
import { ErrorMessage } from '../ui/ErrorMessage'
import { formatDate } from '../ui/formatDate'
import { Loading } from '../ui/Loading'
import { StatusBadge } from './StatusBadge'
import { isSubmissionStatus, statusLabels } from './statusLabels'
import styles from './SubmissionsPage.module.css'

export function SubmissionsPage() {
  const [searchParams, setSearchParams] = useSearchParams()
  const requestedStatus = searchParams.get('status')
  const status = isSubmissionStatus(requestedStatus) ? requestedStatus : undefined
  const list = useInfiniteQuery({
    queryKey: ['submissions', { status }],
    initialPageParam: undefined as string | undefined,
    queryFn: ({ pageParam, signal }) => listSubmissions({ status, cursor: pageParam, signal }),
    getNextPageParam: (lastPage) => lastPage.next_cursor ?? undefined,
  })
  const items = list.data?.pages.flatMap((page) => page.items) ?? []

  function changeStatus(value: string): void {
    const next = new URLSearchParams(searchParams)
    if (isSubmissionStatus(value)) next.set('status', value)
    else next.delete('status')
    setSearchParams(next)
  }

  return (
    <section aria-labelledby="submissions-heading">
      <h1 id="submissions-heading">Заявки</h1>
      <div className={styles.controls}>
        <label className={styles.filter}>
          Статус
          <select value={status ?? ''} onChange={(event) => changeStatus(event.target.value)}>
            <option value="">Все статусы</option>
            {Object.entries(statusLabels).map(([value, label]) => (
              <option key={value} value={value}>{label}</option>
            ))}
          </select>
        </label>
        <button type="button" className="secondary-button" aria-disabled={list.isFetching}
          onClick={() => { if (!list.isFetching) void list.refetch() }}>
          {list.isRefetching ? 'Обновляем…' : 'Обновить'}
        </button>
      </div>

      {list.isPending && <Loading />}
      {list.isError && !list.data && (
        <ErrorMessage message={errorText(list.error)} onRetry={() => { void list.refetch() }} />
      )}
      {list.isRefetchError && <ErrorMessage message={errorText(list.error)} />}
      {list.data && items.length === 0 && (
        <p role="status" className={styles.empty}>{status ? 'Нет заявок с таким статусом' : 'Заявок нет'}</p>
      )}
      {items.length > 0 && (
        <div className={styles.tableFrame} role="region" aria-labelledby="submissions-heading" tabIndex={0}>
          <table className={styles.table} aria-labelledby="submissions-heading">
            <thead>
              <tr>
                <th scope="col">Создана</th>
                <th scope="col">Обновлена</th>
                <th scope="col">Статус</th>
                <th scope="col">Автор</th>
                <th scope="col">Заявка</th>
              </tr>
            </thead>
            <tbody>
              {items.map((item) => (
                <tr key={item.id}>
                  <td><time dateTime={item.created_at}>{formatDate(item.created_at)}</time></td>
                  <td><time dateTime={item.updated_at}>{formatDate(item.updated_at)}</time></td>
                  <td><StatusBadge status={item.status} /></td>
                  <td className={styles.author}>{item.author_ref}</td>
                  <td>
                    <Link to={{ pathname: `/submissions/${encodeURIComponent(item.id)}`, search: searchParams.toString() }} title={item.id}
                      aria-label={`Заявка ${item.id}`}>
                      {item.id.slice(0, 8)}
                    </Link>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {list.hasNextPage && (
        <div className={styles.pagination}>
          {list.isFetchNextPageError && !list.isFetchingNextPage ? (
            <ErrorMessage message={`Не удалось загрузить следующую страницу. ${errorText(list.error)}`}
              onRetry={() => { void list.fetchNextPage() }} />
          ) : (
            <button type="button" className="secondary-button" aria-disabled={list.isFetching}
              onClick={() => { if (!list.isFetching) void list.fetchNextPage() }}>
              {list.isFetchingNextPage ? 'Загружаем…' : 'Показать ещё'}
            </button>
          )}
        </div>
      )}
    </section>
  )
}
