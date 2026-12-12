<script setup lang="ts">
import type { MatchRules, TierQuotaRule } from './types.ts'
import ConfigTagList from './ConfigTagList.vue'
import FieldHelpTip from './FieldHelpTip.vue'
import { formatTokenCount } from '@/utils/format.ts'
import { ArrowDown, ArrowUp, Trash2 } from 'lucide-vue-next'

const TOKEN_PRESETS = [
  { label: '500万', value: 5_000_000 },
  { label: '1000万', value: 10_000_000 },
  { label: '1300万', value: 13_000_000 },
  { label: '1500万', value: 15_000_000 },
  { label: '2500万', value: 25_000_000 },
  { label: '不限', value: null },
]

defineProps<{
  ruleKey: string
  rule: TierQuotaRule
  index: number
  isLast: boolean
}>()

const emit = defineEmits<{
  rename: [newKey: string]
  move: [direction: -1 | 1]
  delete: []
  'update:daily-limit': [val: string]
  'update:token-limit': [val: number | null | string]
  'update:match': [field: keyof MatchRules, tags: string[]]
}>()
</script>

<template>
  <div class="bg-white border border-gray-200/90 rounded-2xl p-4 shadow-2xs space-y-4">
    <!-- Rule Header -->
    <div class="flex flex-wrap items-center justify-between gap-2 border-b border-gray-100 pb-3">
      <div class="flex items-center gap-2">
        <span class="w-5 h-5 rounded-md bg-gray-100 text-gray-700 font-mono text-[11px] font-bold flex items-center justify-center">
          {{ index + 1 }}
        </span>
        <input
          type="text"
          :value="ruleKey"
          class="px-2.5 py-1 bg-gray-50 border border-gray-200 rounded-lg text-xs font-mono font-bold text-gray-900 outline-none focus:bg-white focus:border-brand-500"
          title="修改规则名称"
          @change="emit('rename', ($event.target as HTMLInputElement).value)"
        >
        <span class="px-2 py-0.5 rounded-full text-[11px] font-mono bg-brand-50 text-brand-700 border border-brand-200/60">
          {{ rule.daily_limit }} 次{{ rule.daily_token_limit ? ` / ${formatTokenCount(rule.daily_token_limit)}` : '' }}
        </span>
      </div>

      <div class="flex items-center gap-1">
        <button
          type="button"
          :disabled="index === 0"
          class="p-1.5 text-gray-400 hover:text-gray-700 hover:bg-gray-100 rounded-lg transition-colors cursor-pointer disabled:opacity-30 disabled:cursor-not-allowed"
          title="上移提高匹配优先级"
          @click="emit('move', -1)"
        >
          <ArrowUp class="w-3.5 h-3.5" />
        </button>
        <button
          type="button"
          :disabled="isLast"
          class="p-1.5 text-gray-400 hover:text-gray-700 hover:bg-gray-100 rounded-lg transition-colors cursor-pointer disabled:opacity-30 disabled:cursor-not-allowed"
          title="下移降低匹配优先级"
          @click="emit('move', 1)"
        >
          <ArrowDown class="w-3.5 h-3.5" />
        </button>
        <button
          type="button"
          class="p-1.5 text-gray-400 hover:text-rose-600 hover:bg-rose-50 rounded-lg transition-colors cursor-pointer"
          title="删除此额度规则"
          @click="emit('delete')"
        >
          <Trash2 class="w-3.5 h-3.5" />
        </button>
      </div>
    </div>

    <!-- Quota Inputs -->
    <div class="grid grid-cols-1 md:grid-cols-2 gap-4">
      <div class="space-y-1.5">
        <div class="flex items-center justify-between">
          <label class="text-xs font-semibold text-gray-700">每日请求次数上限 (daily_limit)</label>
          <FieldHelpTip schema-key="quota.daily_limit" />
        </div>
        <div class="flex items-center gap-2">
          <input
            type="number"
            min="1"
            :value="rule.daily_limit"
            class="w-full px-3 py-2 bg-gray-50 border border-gray-200 rounded-xl text-xs font-mono outline-none focus:bg-white focus:border-brand-500 focus:ring-2 focus:ring-brand-500/20"
            @input="emit('update:daily-limit', ($event.target as HTMLInputElement).value)"
          >
          <span class="text-xs text-gray-500 shrink-0">次/日</span>
        </div>
      </div>

      <div class="space-y-1.5">
        <div class="flex items-center justify-between">
          <label class="text-xs font-semibold text-gray-700">每日 Token 上限 (daily_token_limit)</label>
          <FieldHelpTip schema-key="quota.daily_token_limit" />
        </div>
        <div class="flex items-center gap-2">
          <input
            type="number"
            min="1"
            :value="rule.daily_token_limit ?? ''"
            placeholder="留空表示不限制 Token"
            class="w-full px-3 py-2 bg-gray-50 border border-gray-200 rounded-xl text-xs font-mono outline-none focus:bg-white focus:border-brand-500 focus:ring-2 focus:ring-brand-500/20"
            @input="emit('update:token-limit', ($event.target as HTMLInputElement).value)"
          >
          <span class="text-xs text-gray-500 shrink-0 font-mono min-w-[44px] text-right">
            {{ rule.daily_token_limit ? formatTokenCount(rule.daily_token_limit) : '不限' }}
          </span>
        </div>
        <div class="flex items-center gap-1 flex-wrap pt-0.5">
          <button
            v-for="preset in TOKEN_PRESETS"
            :key="preset.label"
            type="button"
            class="px-2 py-0.5 text-[10px] font-mono rounded-md border transition-colors cursor-pointer"
            :class="(rule.daily_token_limit ?? null) === preset.value ? 'bg-brand-50 text-brand-700 border-brand-300 font-semibold' : 'bg-white text-gray-600 border-gray-200 hover:bg-gray-50'"
            @click="emit('update:token-limit', preset.value)"
          >
            {{ preset.label }}
          </button>
        </div>
      </div>
    </div>

    <!-- Match Conditions -->
    <div class="p-3 bg-gray-50/70 border border-gray-200/70 rounded-xl grid grid-cols-1 md:grid-cols-3 gap-3">
      <ConfigTagList
        :model-value="rule.match?.contains || []"
        label="包含关键词 (contains)"
        placeholder="如 hydrogen, flash"
        @update:model-value="emit('update:match', 'contains', $event as string[])"
      />
      <ConfigTagList
        :model-value="rule.match?.prefixes || []"
        label="前缀匹配 (prefixes)"
        placeholder="如 gemini-3.1-"
        @update:model-value="emit('update:match', 'prefixes', $event as string[])"
      />
      <ConfigTagList
        :model-value="rule.match?.exact || []"
        label="精确匹配 (exact)"
        placeholder="如 gemini-4-argon"
        @update:model-value="emit('update:match', 'exact', $event as string[])"
      />
    </div>
  </div>
</template>
