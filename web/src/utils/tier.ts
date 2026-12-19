export function tierBadgeClass(tier?: string | null, bordered = false): string {
  const value = tier || 'Free'
  if (value.startsWith('Ultra')) {
    return bordered
      ? 'bg-purple-100 text-purple-800 border border-purple-300'
      : 'bg-purple-100 text-purple-800'
  }
  if (value === 'Pro') {
    return bordered
      ? 'bg-amber-100 text-amber-800 border border-amber-300'
      : 'bg-amber-100 text-amber-800'
  }
  if (value === 'Plus') {
    return bordered
      ? 'bg-emerald-100 text-emerald-800 border border-emerald-300'
      : 'bg-emerald-100 text-emerald-800'
  }
  return bordered
    ? 'bg-gray-100 text-gray-600 border border-gray-200/80'
    : 'bg-gray-100 text-gray-600'
}
