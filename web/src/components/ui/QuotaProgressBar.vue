<script setup lang="ts">
import { computed } from 'vue'
import { formatTokenCount } from '@/utils/format.ts'

const props = withDefaults(
  defineProps<{
    usedRequests: number
    configuredQuota: number
    quotaUsedPercent: number
    totalTokens?: number
    configuredTokenQuota?: number | null
    tokenQuotaUsedPercent?: number | null
    size?: 'sm' | 'md'
    labeled?: boolean
  }>(),
  {
    totalTokens: 0,
    configuredTokenQuota: null,
    tokenQuotaUsedPercent: null,
    size: 'md',
    labeled: true,
  },
)

const percentRounded = computed(() => Math.round(props.quotaUsedPercent))
const barWidth = computed(() => `${Math.min(100, percentRounded.value)}%`)
const barColorClass = computed(() => {
  if (props.quotaUsedPercent >= 100) return 'bg-amber-500'
  if (props.quotaUsedPercent >= 80) {
    return props.size === 'sm' ? 'bg-yellow-500' : 'bg-amber-400'
  }
  return 'bg-brand-500'
})
</script>

<template>
  <div :class="size === 'sm' ? 'space-y-0.5' : 'space-y-1 font-mono text-[10px]'">
    <div
      class="flex justify-between text-gray-500"
      :class="size === 'sm' ? 'text-[10px]' : ''"
    >
      <span v-if="labeled">今日调用: <strong>{{ usedRequests }}</strong> / {{ configuredQuota }} 次</span>
      <span v-else>{{ usedRequests }}/{{ configuredQuota }}次</span>
      <span>{{ percentRounded }}%</span>
    </div>
    <div
      v-if="configuredTokenQuota"
      class="flex justify-between"
      :class="size === 'sm' ? 'text-[9px] text-gray-400' : 'text-gray-500'"
    >
      <span v-if="labeled">今日 Token: <strong>{{ formatTokenCount(totalTokens) }}</strong> / {{ formatTokenCount(configuredTokenQuota) }}</span>
      <span v-else>{{ formatTokenCount(totalTokens) }}/{{ formatTokenCount(configuredTokenQuota) }}</span>
      <span>{{ Math.round(tokenQuotaUsedPercent || 0) }}%</span>
    </div>
    <div
      v-else-if="labeled && totalTokens > 0"
      class="flex justify-between text-gray-400"
    >
      <span>今日 Token: {{ formatTokenCount(totalTokens) }}</span>
      <span>不限</span>
    </div>
    <div
      class="w-full bg-gray-100 rounded-full overflow-hidden"
      :class="size === 'sm' ? 'h-1' : 'h-1.5'"
    >
      <div
        class="rounded-full transition-all duration-300"
        :class="[size === 'sm' ? 'h-1' : 'h-1.5', barColorClass]"
        :style="{ width: barWidth }"
      />
    </div>
  </div>
</template>
