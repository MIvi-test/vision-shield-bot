import { ApiError } from './errors'
import { apiRequest } from './http'
import type { SubmissionDetail, SubmissionFilters, SubmissionPage } from './types'

export function listSubmissions({ status, cursor, limit, signal }: SubmissionFilters & {
  signal?: AbortSignal
} = {}): Promise<SubmissionPage> {
  const query = new URLSearchParams()
  if (status !== undefined) query.set('status', status)
  if (cursor !== undefined) query.set('cursor', cursor)
  if (limit !== undefined) query.set('limit', String(limit))
  const search = query.size ? `?${query}` : ''
  return apiRequest<SubmissionPage>(`/submissions${search}`, { signal })
}

export async function getSubmission(id: string, signal?: AbortSignal): Promise<SubmissionDetail> {
  // URL parsing treats these path segments as navigation, even after percent encoding.
  if (id === '' || id === '.' || id === '..') throw new ApiError(422, 'validation_error')
  return apiRequest<SubmissionDetail>(`/submissions/${encodeURIComponent(id)}`, { signal })
}
