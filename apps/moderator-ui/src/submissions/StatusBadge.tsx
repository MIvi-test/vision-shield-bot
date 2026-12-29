import { isSubmissionStatus, statusLabels } from './statusLabels'
import styles from './SubmissionsPage.module.css'

export function StatusBadge({ status }: { status: string }) {
  return (
    <span className={styles.badge} data-status={status}>
      {isSubmissionStatus(status) ? statusLabels[status] : status}
    </span>
  )
}
