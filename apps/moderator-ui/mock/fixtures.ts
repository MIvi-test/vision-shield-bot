import type { HistoryEntry, SubmissionDetail, SubmissionStatus } from '../src/api/types.ts'

const regularStatuses = [
  'awaiting_consent', 'validating', 'moderating', 'review_required', 'approved', 'rejected',
] as const satisfies readonly SubmissionStatus[]

export const submissionStatuses = [...regularStatuses, 'processing_failed'] as const

const campaignId = '6c1e0b9a-52d3-4f7e-8a40-1b2c3d4e5f60'
const startTime = Date.UTC(2026, 10, 3, 10)

export function createSubmissions(): SubmissionDetail[] {
  return Array.from({ length: 45 }, (_, index) => {
    const status = index === 6 ? 'processing_failed' : regularStatuses[index % regularStatuses.length]
    const time = startTime + Math.max(0, index - 1) * 60_000
    const createdAt = new Date(time).toISOString()
    const updatedAt = status === 'awaiting_consent' ? createdAt : new Date(time + 15_000).toISOString()
    const history: HistoryEntry[] = [{
      id: index * 10 + 1,
      occurred_at: createdAt,
      from_status: null,
      to_status: 'awaiting_consent',
      reason_code: 'PHOTO_RECEIVED',
      actor: 'user',
    }]
    const consent = status === 'awaiting_consent' ? null : {
      rules_version: 'rules-v1',
      accepted_at: new Date(time + 5_000).toISOString(),
    }
    if (consent) {
      history.push({
        id: index * 10 + 2, occurred_at: consent.accepted_at,
        from_status: 'awaiting_consent', to_status: 'validating',
        reason_code: 'CONSENT_ACCEPTED', actor: 'user',
      })
    }
    if (status !== 'awaiting_consent' && status !== 'validating') {
      history.push({
        id: index * 10 + 3, occurred_at: updatedAt,
        from_status: 'validating', to_status: status,
        reason_code: null, actor: 'system',
      })
    }
    return {
      id: `00000000-0000-4000-8000-${String(index + 1).padStart(12, '0')}`,
      status,
      created_at: createdAt,
      updated_at: history[history.length - 1].occurred_at,
      author_ref: `usr_${(index + 1).toString(16).padStart(32, '0')}`,
      campaign_id: campaignId,
      version: history.length,
      consent,
      history,
    }
  })
}
