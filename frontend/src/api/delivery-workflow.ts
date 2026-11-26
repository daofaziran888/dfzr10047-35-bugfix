/**
 * 交付工作流接口：解析产物轮次、实际列校验回执、投递申请、写入与查收。
 * 所有数据都来自后端对「实际解析产物」签发的回执，不使用契约约定列冒充产物。
 */
import { request } from './client'

export type ParseArtifact = {
  artifact_id: string
  contract_no: string
  intake_batch: string
  round_no: number
  columns: string[]
  row_count: number
  created_at: string
  has_unreviewed_quarantine: boolean
  superseded: boolean
}

export type ValidationReceipt = {
  receipt_id: string
  contract_no: string
  artifact_id: string
  round_no: number
  passed: boolean
  actual_columns: string[]
  actual_rows: number
  missing_columns: string[]
  extra_columns: string[]
  missing_mandatory: string[]
  min_rows: number
  failures: string[]
  check_time: string
}

export type DeliverRequestRow = {
  request_id: string
  contract_no: string
  target_path: string
  output_format: string
  receipt_id: string
  artifact_id: string
  round_no: number
  actual_columns: string[]
  row_count: number
  created_at: string
  status: string
  reject_reason: string
  written_columns: string[]
  written_rows: number
  deliver_time: string
  write_unknown: boolean
  confirmation_token: string
}

type Wrapped<T> = { ok: boolean; message: string; data: T }

async function call<T>(path: string, body?: unknown): Promise<Wrapped<T>> {
  const response = await request(path, body === undefined ? undefined : {
    method: 'POST',
    body: JSON.stringify(body),
  })
  return (await response.json()) as Wrapped<T>
}

export async function listArtifacts(contractNo: string): Promise<ParseArtifact[]> {
  const response = await request(
    `/api/delivery-workflow/artifacts?contract_no=${encodeURIComponent(contractNo)}`,
  )
  const payload = (await response.json()) as Wrapped<ParseArtifact[]>
  return payload.data ?? []
}

export async function listRequests(contractNo = ''): Promise<DeliverRequestRow[]> {
  const response = await request(
    `/api/delivery-workflow/requests?contract_no=${encodeURIComponent(contractNo)}`,
  )
  const payload = (await response.json()) as Wrapped<DeliverRequestRow[]>
  return payload.data ?? []
}

export function registerArtifact(
  contractNo: string,
  columns: string[],
  rows: Record<string, string>[],
  createdAt: string,
): Promise<Wrapped<ParseArtifact>> {
  return call('/api/delivery-workflow/artifacts', {
    contract_no: contractNo,
    columns,
    rows,
    created_at: createdAt,
  })
}

export function validateArtifact(
  artifactId: string,
  checkTime: string,
): Promise<Wrapped<ValidationReceipt>> {
  return call('/api/delivery-workflow/validate', {
    artifact_id: artifactId,
    check_time: checkTime,
  })
}

export function requestDelivery(
  contractNo: string,
  targetPath: string,
  outputFormat: string,
  createdAt: string,
  artifactId = '',
): Promise<Wrapped<DeliverRequestRow>> {
  return call('/api/delivery-workflow/requests', {
    contract_no: contractNo,
    target_path: targetPath,
    output_format: outputFormat,
    created_at: createdAt,
    artifact_id: artifactId,
  })
}

export function sendDelivery(
  requestId: string,
  deliverTime: string,
  simulateInterrupt = false,
): Promise<Wrapped<DeliverRequestRow>> {
  return call('/api/delivery-workflow/send', {
    request_id: requestId,
    deliver_time: deliverTime,
    simulate_interrupt: simulateInterrupt,
  })
}

export function reconcileDelivery(
  requestId: string,
  actuallyWritten: boolean,
  reconcileTime: string,
): Promise<Wrapped<DeliverRequestRow>> {
  return call('/api/delivery-workflow/reconcile', {
    request_id: requestId,
    actually_written: actuallyWritten,
    reconcile_time: reconcileTime,
  })
}

export type ResumeDetail = {
  request: DeliverRequestRow
  receipt: ValidationReceipt | null
  artifact: ParseArtifact | null
  latest_artifact: ParseArtifact | null
  latest_receipt: ValidationReceipt | null
  eligible: boolean
  target_already_delivered: boolean
}

export async function resumeRequest(requestId: string): Promise<Wrapped<ResumeDetail>> {
  const response = await request(
    `/api/delivery-workflow/requests/${encodeURIComponent(requestId)}/resume`,
  )
  return (await response.json()) as Wrapped<ResumeDetail>
}
