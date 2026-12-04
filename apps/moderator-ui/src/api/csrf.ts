let csrfToken: string | undefined

export function setCsrfToken(token: string): void {
  csrfToken = token
}

export function getCsrfToken(): string | undefined {
  return csrfToken
}

export function clearCsrfToken(): void {
  csrfToken = undefined
}
