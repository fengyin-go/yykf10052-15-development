/** 在线验证批量续查 / 异常告警续办工作流接口封装。 */
import { fetchJson, request } from './client'

export interface RecheckTarget {
  key: string
  证书标签: string
  cert_key: string
  证书编号: string
  验证编号: string
  原验证编号: string
  颁发方: string
  有效期至: string
  结论生效时刻: string
  原颁发请求号: string
  负责人: string
  本轮截点: string
  纳入本轮: boolean
  in_round: boolean
  默认勾选: boolean
  不可选原因: string | null
}

export interface RecheckCheck {
  key: string
  label: string
  pass: boolean
  detail?: string
}

export type AggregateRow = Record<string, any>

export interface RecheckSnapshot {
  ok: boolean
  场景: string
  场景日期: string
  本轮截点: string
  钟面时刻: string
  active_round: number
  targets: RecheckTarget[]
  batches: AggregateRow[]
  tickets: AggregateRow[]
  evidences: AggregateRow[]
  corrections: AggregateRow[]
  alerts: AggregateRow[]
  events: AggregateRow[]
  conclusions: AggregateRow[]
  issuer_requests: Record<string, AggregateRow>
  script: Record<string, boolean>
  checks: RecheckCheck[]
  assertions: Record<string, boolean>
  all_passed: boolean
}

export interface ActionEnvelope {
  ok: boolean
  message: string
  snapshot?: RecheckSnapshot
}

async function postAction(path: string, body: Record<string, unknown> = {}): Promise<ActionEnvelope> {
  const response = await request(path, { method: 'POST', body: JSON.stringify(body) })
  const data = (await response.json().catch(() => ({}))) as ActionEnvelope & { detail?: string }
  if (!response.ok) {
    throw new Error(data.detail || data.message || `接口返回 ${response.status}`)
  }
  return data
}

export function fetchScenario(): Promise<RecheckSnapshot> {
  return fetchJson<RecheckSnapshot>('/api/recheck/scenario')
}

export function resetScenario(): Promise<ActionEnvelope> {
  return postAction('/api/recheck/reset')
}

export function submitBatch(certKeys: string[], operator?: string): Promise<ActionEnvelope> {
  return postAction('/api/recheck/batches', { cert_keys: certKeys, operator })
}

export function deliverCorrection(certKey = 'V1'): Promise<ActionEnvelope> {
  return postAction('/api/recheck/corrections/deliver', { cert_key: certKey })
}

export function acceptAlert(alertRef: string | number): Promise<ActionEnvelope> {
  return postAction(`/api/recheck/alerts/${encodeURIComponent(String(alertRef))}/accept`)
}

export function handleAlert(alertRef: string | number): Promise<ActionEnvelope> {
  return postAction(`/api/recheck/alerts/${encodeURIComponent(String(alertRef))}/handle`)
}

export function simulateLateProof(certKey = 'V2'): Promise<ActionEnvelope> {
  return postAction('/api/recheck/issuer/late-response', { cert_key: certKey })
}

export function recoverIssuer(certKey = 'V2'): Promise<ActionEnvelope> {
  return postAction('/api/recheck/issuer/recover', { cert_key: certKey })
}

export function runFullScript(): Promise<ActionEnvelope> {
  return postAction('/api/recheck/run-script')
}
