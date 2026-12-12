export interface SystemConfig {
  port: number
  signer_mode?: string
  signer_ready?: boolean
  signer_running?: boolean
  proxy_configured: boolean
  auth_enabled: boolean
  yaml_content: string
  log_level?: string
  dump_requests?: boolean
  debug_env_active?: boolean
  dump_to_file?: boolean
  dump_dir?: string
}
export interface UpdateLoggingConfigRequest {
  level?: string
  dump_requests?: boolean
  dump_to_file?: boolean
  dump_dir?: string
}
export interface UpdateLoggingConfigResponse {
  ok: boolean
  log_level: string
  dump_requests: boolean
  debug_env_active: boolean
  dump_to_file: boolean
  dump_dir: string
}

export interface HealthCheckResponse {
  status: string
}
export interface ApiKeyItem {
  name: string
  key: string
  created_at?: string | null
}

export interface CreateApiKeyRequest {
  name?: string
  key?: string
}

export interface UpdateApiKeyRequest {
  name: string
}

export interface CallRecordItem {
  id: string
  timestamp: string
  endpoint: string
  model: string
  account_id: string
  account_name: string
  auth_user: string
  tier: string
  status: 'success' | 'rate_limited' | 'error' | string
  http_status: number
  stream: boolean
  duration_ms: number
  ttft_ms?: number | null
  prompt_tokens: number
  completion_tokens: number
  reasoning_tokens: number
  cached_tokens: number
  total_tokens: number
  finish_reason?: string | null
  error_message: string
  cooldown_seconds?: number | null
  limit_unit: string
  limit_value?: number | null
  dimension?: string
}

export interface CallRecordsSummary {
  total: number
  success: number
  rate_limited: number
  error: number
  total_tokens: number
  avg_duration_ms: number
  avg_ttft_ms?: number | null
}

export interface CallRecordsAccountOption {
  id: string
  name: string
  auth_user: string
}

export interface CallRecordsResponse {
  total: number
  limit: number
  offset: number
  items: CallRecordItem[]
  summary: CallRecordsSummary
  models: string[]
  accounts: CallRecordsAccountOption[]
}

export interface CallRecordsQuery {
  limit?: number
  offset?: number
  status?: string
  model?: string
  account_id?: string
  search?: string
}
