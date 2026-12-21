import type { FieldOption } from './schema.ts'
import type { SafetySettingsMap } from './types.ts'

export const STANDARD_TIERS: string[] = ['Free', 'Plus', 'Pro', 'Ultra', 'Ultra_20X']

export const DEFAULT_SAFETY_SETTINGS: SafetySettingsMap = {
  Harassment: 5,
  Hate: 5,
  'Sexually Explicit': 5,
  'Dangerous Content': 5,
}

export const TOKEN_PRESETS: { label: string; value: number | null }[] = [
  { label: '500万', value: 5_000_000 },
  { label: '1000万', value: 10_000_000 },
  { label: '1300万', value: 13_000_000 },
  { label: '1500万', value: 15_000_000 },
  { label: '2500万', value: 25_000_000 },
  { label: '不限', value: null },
]

export const TOOL_SUGGESTIONS = [
  { label: '网页+图片搜索', value: 'google_search_and_image_search', description: '适用于生图模型 (支持搜索参考图)' },
  { label: 'Google 网页搜索', value: 'google_search', description: '常规文本问答联网搜索' },
  { label: '仅图片搜索', value: 'image_search', description: '仅用于图像检索' },
  { label: '代码执行 (Python)', value: 'code_execution', description: '文本模型 Python 计算与绘图' },
  { label: 'Google 地图', value: 'google_maps', description: '地理与地图位置检索' },
  { label: '网页抓取与上下文', value: 'url_context', description: '提取 URL 内容上下文' },
]

export const IMAGE_MODE_OPTIONS: FieldOption[] = [
  { value: 'image_only', label: '仅输出图片 (image_only)', description: '推荐：适合第三方画图客户端', recommended: true },
  { value: 'text_and_image', label: '文字与图片混排 (text_and_image)', description: '包含提示词分析与图片实体' },
  { value: null, label: '遵循上游默认 (Null)', description: '不干预上游默认行为' },
]

export const THINKING_LEVEL_OPTIONS: FieldOption[] = [
  { value: 'MINIMAL', label: '最小思考 (MINIMAL)', description: '生图或即时问答推荐', recommended: true },
  { value: 'LOW', label: '轻度思考 (LOW)', description: '兼顾速度与简单推理' },
  { value: 'MEDIUM', label: '中度思考 (MEDIUM)', description: '平衡模式' },
  { value: 'HIGH', label: '深度思考 (HIGH)', description: '复杂推理模型推荐' },
  { value: 'XHIGH', label: '极深思考 (XHIGH)', description: '深度推理档位（需上游模型支持）' },
  { value: null, label: '遵循模型默认 (Null)', description: '遵循模型默认' },
]

export const MEDIA_RESOLUTION_OPTIONS: FieldOption[] = [
  { value: 'HIGH', label: '高分辨率 (HIGH)', description: '原图细节，多模态推荐', recommended: true },
  { value: 'MEDIUM', label: '标准清晰度 (MEDIUM)', description: '标准分辨率' },
  { value: 'LOW', label: '低画质缩略 (LOW)', description: '节省 Token' },
  { value: null, label: '遵循默认 (Null)', description: '遵循上游默认' },
]
