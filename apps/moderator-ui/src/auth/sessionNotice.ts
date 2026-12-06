export type SessionNotice = 'expired' | 'logged_out'

let notice: SessionNotice | undefined

export function setSessionNotice(next: SessionNotice | undefined): void {
  notice = next
}

export function getSessionNotice(): SessionNotice | undefined {
  return notice
}
