import type { components, operations } from './schema.d.ts'

type Schemas = components['schemas']

export type LoginRequest = Schemas['LoginRequest']
export type LoginResponse = Schemas['LoginResponse']
export type CurrentUser = Schemas['CurrentUser']
export type Role = Schemas['Role']
export type Submission = Schemas['Submission']
export type SubmissionStatus = Schemas['SubmissionStatus']
export type SubmissionDetail = Schemas['SubmissionDetail']
export type SubmissionPage = Schemas['SubmissionPage']
export type HistoryEntry = Schemas['HistoryEntry']
export type ApiErrorBody = Schemas['Error']
export type SubmissionFilters = NonNullable<operations['listSubmissions']['parameters']['query']>
