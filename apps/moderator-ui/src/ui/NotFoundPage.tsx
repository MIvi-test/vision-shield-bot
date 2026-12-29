import { Link } from 'react-router'

export function NotFoundPage() {
  return (
    <main className="page-content">
      <h1>Страница не найдена</h1>
      <Link to="/submissions">Перейти к списку заявок</Link>
    </main>
  )
}
