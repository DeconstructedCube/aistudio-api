<script setup lang="ts">
import { computed } from 'vue'
import type { AccountWithStats } from '@/types/accounts.ts'
import { CheckCircle2, Clock, AlertCircle } from 'lucide-vue-next'
import { formatCooldown, formatRateLimitTag } from '@/utils/format.ts'

const props = defineProps<{
  account: AccountWithStats
  active: boolean
  isEnabled: boolean
  activeCooldownModels: Array<[string, number]>
}>()

const maxCooldownSeconds = computed(() => {
  if (!props.activeCooldownModels.length) return Number(props.account.cooldown_remaining || 0)
  return Math.max(...props.activeCooldownModels.map(([, sec]) => Number(sec) || 0))
})

const cooldownTooltip = computed(() => {
  if (!props.activeCooldownModels.length) return '该账号部分模型处于 429 冷却中'
  const today = props.account.today_models || {}
  return props.activeCooldownModels
    .map(([m, sec]) => {
      const clean = m.replace(/^models\//, '')
      const detail = today[m]
      const dim = formatRateLimitTag(detail?.last_limit_dimension, detail?.last_limit_unit)
      const tag = dim ? ` [${dim}]` : ''
      return `${clean}: ${formatCooldown(sec)}${tag}`
    })
    .join('\n')
})
</script>

<template>
  <div
    v-if="!isEnabled"
    class="inline-flex items-center gap-1 text-[11px] font-semibold text-gray-500 bg-gray-100 px-2 py-0.5 rounded-full border border-gray-200"
  >
    <span>已停用</span>
  </div>
  <div
    v-else-if="account.session_expired"
    class="inline-flex items-center gap-1.5 text-[11px] font-semibold text-rose-700 bg-rose-50 px-2 py-0.5 rounded-full border border-rose-200"
    title="该账号登录态已失效，已被系统禁用。更新 Cookie 凭据后可点击恢复。"
  >
    <AlertCircle class="w-3 h-3 text-rose-600" />
    <span>登录态失效</span>
  </div>
  <div
    v-else-if="active"
    class="inline-flex items-center gap-1 text-[11px] font-semibold text-emerald-700 bg-emerald-50 px-2 py-0.5 rounded-full border border-emerald-200"
  >
    <CheckCircle2 class="w-3 h-3" />
    <span>当前激活</span>
  </div>
  <div
    v-else-if="account.is_available === false || activeCooldownModels.length > 0"
    class="inline-flex items-center gap-1 text-[11px] font-semibold px-2 py-0.5 rounded-full border"
    :class="
      account.is_available === false
        ? 'text-rose-700 bg-rose-50 border-rose-200'
        : 'text-amber-700 bg-amber-50 border-amber-200'
    "
    :title="cooldownTooltip"
  >
    <Clock class="w-3 h-3" />
    <span v-if="activeCooldownModels.length > 0">
      429 ({{ activeCooldownModels.length }}模型 · {{ formatCooldown(maxCooldownSeconds) }})
    </span>
    <span v-else>配额耗尽</span>
  </div>
  <div
    v-else
    class="text-[11px] text-gray-400 font-medium"
  >
    就绪
  </div>
</template>
