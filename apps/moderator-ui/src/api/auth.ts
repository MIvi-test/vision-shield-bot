import { clearCsrfToken, setCsrfToken } from './csrf'
import { ApiError } from './errors'
import { apiRequest } from './http'
import type { CurrentUser, LoginRequest, LoginResponse } from './types'

export async function login(credentials: LoginRequest): Promise<CurrentUser> {
  const response = await apiRequest<LoginResponse>('/auth/login', { method: 'POST', body: credentials })
  setCsrfToken(response.csrf_token)
  return response.user
}

export async function logout(): Promise<void> {
  try {
    await apiRequest('/auth/logout', { method: 'POST' })
    clearCsrfToken()
  } catch (error) {
    if (error instanceof ApiError && error.status === 401) clearCsrfToken()
    throw error
  }
}

export async function fetchSession(signal?: AbortSignal): Promise<CurrentUser | null> {
  try {
    const response = await apiRequest<LoginResponse>('/auth/me', { signal })
    setCsrfToken(response.csrf_token)
    return response.user
  } catch (error) {
    if (error instanceof ApiError && error.status === 401) {
      clearCsrfToken()
      return null
    }
    throw error
  }
}
