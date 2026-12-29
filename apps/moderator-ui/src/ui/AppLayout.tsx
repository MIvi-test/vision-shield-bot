import type { ReactNode } from 'react'
import { Link } from 'react-router'
import { ErrorMessage } from './ErrorMessage'
import styles from './AppLayout.module.css'

interface AppLayoutProps {
  username: string
  roleLabel: string
  isSigningOut: boolean
  signOutFailed: boolean
  onSignOut: () => void
  children: ReactNode
}

export function AppLayout({ username, roleLabel, isSigningOut, signOutFailed, onSignOut, children }: AppLayoutProps) {
  return (
    <>
      <header className={styles.header}>
        <div className={styles.headerContent}>
          <Link className={styles.title} to="/submissions">Панель модератора</Link>
          <div className={styles.account}>
            <div className={styles.identity}>
              <span className={styles.username}>{username}</span>
              <span className={styles.role}>{roleLabel}</span>
            </div>
            <button type="button" className="secondary-button" disabled={isSigningOut} onClick={onSignOut}>
              {isSigningOut ? 'Выходим…' : 'Выйти'}
            </button>
          </div>
        </div>
      </header>
      <main className="page-content">
        {signOutFailed && <ErrorMessage message="Не удалось завершить сессию. Повторите выход." />}
        {children}
      </main>
    </>
  )
}
