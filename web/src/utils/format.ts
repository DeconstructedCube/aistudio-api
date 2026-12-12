export function formatDate(
  date?: string | Date | null,
  opts: { withSeconds?: boolean } = {}
): string {
  if (!date) return '-'
  const d = typeof date === 'string' ? new Date(date) : date
  if (Number.isNaN(d.getTime())) {
    return typeof date === 'string' ? date : '-'
  }
  return d.toLocaleString('zh-CN', {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    ...(opts.withSeconds ? { second: '2-digit' } : {}),
  })
}

export function formatTokenCount(tokens?: number | null): string {
  if (tokens === null || tokens === undefined || Number.isNaN(tokens)) return '-'
  if (tokens >= 10_000) {
    const wan = tokens / 10_000
    return `${Number.isInteger(wan) ? wan : wan.toFixed(1)}万`
  }
  return tokens.toLocaleString()
}

export function formatCooldown(seconds?: number | null): string {
  if (seconds === null || seconds === undefined || Number.isNaN(seconds) || seconds <= 0) {
    return '0秒'
  }
  const s = Math.ceil(seconds)
  const days = Math.floor(s / 86400)
  const hours = Math.floor((s % 86400) / 3600)
  const mins = Math.floor((s % 3600) / 60)
  const secs = s % 60
  if (days > 0) {
    return hours > 0 ? `${days}天${hours}时` : `${days}天`
  }
  if (hours > 0) {
    return mins > 0 ? `${hours}时${mins}分` : `${hours}小时`
  }
  if (mins > 0) {
    return secs > 0 ? `${mins}分${secs}秒` : `${mins}分`
  }
  return `${secs}秒`
}

export function formatUnlockTime(seconds?: number | null, untilIso?: string | null): string {
  let target: Date | null = null
  if (untilIso) {
    const d = new Date(untilIso)
    if (!Number.isNaN(d.getTime())) target = d
  }
  if (!target && seconds && seconds > 0) {
    target = new Date(Date.now() + seconds * 1000)
  }
  if (!target) return ''
  return target.toLocaleTimeString('zh-CN', {
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  })
}

export function formatDurationMs(ms?: number | null): string {
  if (ms === null || ms === undefined || Number.isNaN(ms) || ms <= 0) return '-'
  if (ms < 1000) return `${Math.round(ms)}ms`
  return `${(ms / 1000).toFixed(ms >= 10000 ? 1 : 2)}s`
}

export function formatRateLimitTag(dimension?: string | null, unit?: string | null): string {
  const d = (dimension || '').toLowerCase()
  const u = (unit || '').toLowerCase()
  if (d === 'token') return u === 'day' ? 'TPD' : 'TPM'
  if (d === 'request') return u === 'day' ? 'RPD' : 'RPM'
  if (u === 'day') return '日限额'
  if (u === 'minute') return '分限额'
  return ''
}
