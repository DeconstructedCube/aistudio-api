import { ref, computed, onMounted, onUnmounted } from 'vue'

export function usePacificMidnightCountdown() {
  const nowTick = ref(Date.now())
  let midnightTickTimer: ReturnType<typeof setInterval> | null = null

  onMounted(() => {
    midnightTickTimer = setInterval(() => {
      nowTick.value = Date.now()
    }, 60_000)
  })

  onUnmounted(() => {
    if (midnightTickTimer) {
      clearInterval(midnightTickTimer)
      midnightTickTimer = null
    }
  })

  const hoursUntilPacificMidnight = computed(() => {
    const now = new Date(nowTick.value)
    try {
      const parts = new Intl.DateTimeFormat('en-US', {
        timeZone: 'America/Los_Angeles',
        hour: 'numeric',
        minute: 'numeric',
        hour12: false,
      }).formatToParts(now)
      const h = Number(parts.find((p) => p.type === 'hour')?.value ?? 0) % 24
      const m = Number(parts.find((p) => p.type === 'minute')?.value ?? 0)
      return `${23 - h} 小时 ${59 - m} 分`
    } catch {
      const utcNow = now.getTime() + now.getTimezoneOffset() * 60000
      const pacificNow = new Date(utcNow - 8 * 3600000)
      return `${23 - pacificNow.getHours()} 小时 ${59 - pacificNow.getMinutes()} 分`
    }
  })

  return { hoursUntilPacificMidnight }
}
