<script setup lang="ts">
import { computed } from 'vue'
import type { CallRecordsSummary } from '@/types/system.ts'
import StatCard from '@/components/ui/StatCard.vue'
import { formatDurationMs, formatTokenCount } from '@/utils/format.ts'
import { ScrollText, AlertTriangle, Clock, Cpu } from 'lucide-vue-next'

const props = defineProps<{
  summary: CallRecordsSummary
}>()

const successRateDisplay = computed(() => {
  const total = props.summary.total
  if (!total) return '0%'
  return `${((props.summary.success / total) * 100).toFixed(1)}%`
})
</script>

<template>
  <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
    <StatCard
      label="筛选记录数"
      :value="summary.total"
      :sub-value="`成功率 ${successRateDisplay}`"
      color="default"
    >
      <template #icon>
        <ScrollText class="w-4 h-4 text-brand-600" />
      </template>
    </StatCard>

    <StatCard
      label="成功 / 429 限流"
      :value="`${summary.success} / ${summary.rate_limited}`"
      :sub-value="`错误 ${summary.error} 次`"
      :color="summary.rate_limited > 0 ? 'amber' : 'green'"
    >
      <template #icon>
        <AlertTriangle class="w-4 h-4 text-amber-500" />
      </template>
    </StatCard>

    <StatCard
      label="平均耗时"
      :value="formatDurationMs(summary.avg_duration_ms)"
      :sub-value="summary.avg_ttft_ms ? `平均首字 ${formatDurationMs(summary.avg_ttft_ms)}` : undefined"
      color="default"
    >
      <template #icon>
        <Clock class="w-4 h-4 text-blue-600" />
      </template>
    </StatCard>

    <StatCard
      label="累计 Tokens"
      :value="formatTokenCount(summary.total_tokens)"
      :sub-value="`${summary.total_tokens.toLocaleString()} tokens`"
      color="default"
    >
      <template #icon>
        <Cpu class="w-4 h-4 text-purple-600" />
      </template>
    </StatCard>
  </div>
</template>
