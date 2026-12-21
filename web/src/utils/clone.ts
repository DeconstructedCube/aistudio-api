import { toRaw } from 'vue'

/**
 * 安全深拷贝函数：递归解包 Vue 响应式 Proxy，避免 structuredClone 抛出 DataCloneError。
 */
export function deepClone<T>(value: T): T {
  const raw = toRaw(value)
  if (raw === null || typeof raw !== 'object') {
    return raw
  }
  if (raw instanceof Date) {
    return new Date(raw.getTime()) as T
  }
  if (Array.isArray(raw)) {
    return raw.map((item) => deepClone(item)) as T
  }
  const result: Record<string, unknown> = {}
  for (const [k, v] of Object.entries(raw as Record<string, unknown>)) {
    result[k] = deepClone(v)
  }
  return result as T
}
