<script setup lang="ts">
import type { TierQuotaTierConfig } from './types.ts'
import FieldHelpTip from './FieldHelpTip.vue'
import { formatTokenCount } from '@/utils/format.ts'
import { Gauge, Sparkles } from 'lucide-vue-next'

defineProps<{
  selectedTier: string
  tierData: TierQuotaTierConfig
}>()

const emit = defineEmits<{
  update: [field: 'default_limit' | 'default_token_limit', rawVal: string]
}>()
</script>

<template>
  <div class="p-4 bg-gray-50/70 border border-gray-200/80 rounded-2xl grid grid-cols-1 md:grid-cols-2 gap-4">
    <div class="space-y-1.5">
      <div class="flex items-center justify-between">
        <label class="text-xs font-bold text-gray-800 flex items-center gap-1.5">
          <Gauge class="w-3.5 h-3.5 text-brand-600" />
          <span>{{ selectedTier }} 默认请求额度 (default_limit)</span>
        </label>
        <FieldHelpTip schema-key="quota.default_limit" />
      </div>
      <div class="flex items-center gap-2">
        <input
          type="number"
          min="1"
          :value="tierData.default_limit ?? 20"
          class="w-full px-3 py-2 bg-white border border-gray-200 rounded-xl text-xs font-mono outline-none focus:border-brand-500 focus:ring-2 focus:ring-brand-500/20"
          @input="emit('update', 'default_limit', ($event.target as HTMLInputElement).value)"
        >
        <span class="text-xs text-gray-500 shrink-0">次/日</span>
      </div>
    </div>

    <div class="space-y-1.5">
      <div class="flex items-center justify-between">
        <label class="text-xs font-bold text-gray-800 flex items-center gap-1.5">
          <Sparkles class="w-3.5 h-3.5 text-brand-600" />
          <span>{{ selectedTier }} 默认 Token 上限 (可选)</span>
        </label>
        <FieldHelpTip schema-key="quota.daily_token_limit" />
      </div>
      <div class="flex items-center gap-2">
        <input
          type="number"
          min="1"
          :value="tierData.default_token_limit ?? ''"
          placeholder="留空表示不限制 Token"
          class="w-full px-3 py-2 bg-white border border-gray-200 rounded-xl text-xs font-mono outline-none focus:border-brand-500 focus:ring-2 focus:ring-brand-500/20"
          @input="emit('update', 'default_token_limit', ($event.target as HTMLInputElement).value)"
        >
        <span class="text-xs text-gray-500 shrink-0 font-mono">
          {{ tierData.default_token_limit ? formatTokenCount(tierData.default_token_limit) : '不限' }}
        </span>
      </div>
    </div>
  </div>
</template>
