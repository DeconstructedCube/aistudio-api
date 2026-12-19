/**
 * aistudio-api 配置项规范与描述体系
 * 集中管理所有配置字段的元数据、类型、说明、推荐值与业务原理。
 */

import { MODEL_DEFAULTS_SCHEMA } from './schema/modelDefaults.ts'
import { QUOTAS_SCHEMA } from './schema/quotas.ts'
import { ROTATOR_SCHEMA } from './schema/rotator.ts'

export interface FieldOption {
  value: string | number | boolean | null
  label: string
  description?: string
  badge?: string
  recommended?: boolean
}

export interface FieldDefinition {
  key: string
  title: string
  category: 'profiles' | 'match' | 'tools' | 'generation' | 'safety' | 'overrides' | 'system' | 'quotas' | 'paid' | 'rotator'
  type: 'string' | 'number' | 'boolean' | 'select' | 'tags' | 'safety_matrix' | 'indexes'
  description: string
  explanation: string
  defaultValue?: unknown
  recommendedValue?: unknown
  options?: FieldOption[]
  suggestions?: { label: string; value: string | number; description?: string }[]
  tags?: string[]
}

const SYSTEM_SCHEMA: Record<string, FieldDefinition> = {
  api_keys: {
    key: 'api_keys',
    title: '客户端 API 密钥列表',
    category: 'system',
    type: 'tags',
    description: '用于校验入站 OpenAI / Gemini API 请求的密钥列表（支持字符串或带 name/key/created_at 的对象）。',
    explanation: '留空时接口允许开放访问；配置一个或多个密钥后，客户端必须在请求头中携带匹配的 API Key。',
    defaultValue: [],
    tags: ['系统配置', '鉴权安全'],
  },
  logging: {
    key: 'logging',
    title: '日志与报文转储配置',
    category: 'system',
    type: 'string',
    description: '控制服务日志输出级别（level）以及是否转储请求/响应报文（dump_requests、dump_to_file、dump_dir）。',
    explanation: '可在系统设置页的「日志与调试」卡片中在线修改并立即热生效。',
    defaultValue: { level: 'INFO', dump_requests: false },
    tags: ['系统配置', '调试日志'],
  },
  account_presets: {
    key: 'account_presets',
    title: '账号池预设方案',
    category: 'system',
    type: 'string',
    description: '保存可一键切换的账号启用策略快照（系统内置方案与自定义快照）。',
    explanation: '支持按全部启用、订阅层级过滤、分组过滤或账号 ID 快照快速切换调度池。',
    defaultValue: [],
    tags: ['系统配置', '账号管理'],
  },
}

export const CONFIG_SCHEMA: Record<string, FieldDefinition> = {
  ...MODEL_DEFAULTS_SCHEMA,
  ...QUOTAS_SCHEMA,
  ...ROTATOR_SCHEMA,
  ...SYSTEM_SCHEMA,
}

export const SCHEMA_CATEGORIES = [
  { key: 'quotas', label: '订阅每日额度' },
  { key: 'paid', label: '付费准入规则' },
  { key: 'rotator', label: '调度与冷却策略' },
  { key: 'profiles', label: '模型分组规则' },
  { key: 'overrides', label: '单模型覆盖规则' },
  { key: 'match', label: '模型名称匹配' },
  { key: 'tools', label: '内置工具配置' },
  { key: 'generation', label: '生成与思考参数' },
  { key: 'safety', label: '安全拦截等级' },
  { key: 'system', label: '系统与全局配置' },
]
