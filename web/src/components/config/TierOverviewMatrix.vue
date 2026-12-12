<script setup lang="ts">
import { ref } from 'vue'
import type { TierQuotaRule, TierQuotaTierConfig, TierQuotasConfig } from './types.ts'
import { formatTokenCount } from '@/utils/format.ts'
import { ChevronDown, ChevronRight, Table2 } from 'lucide-vue-next'

const props = defineProps<{
  tierQuotas: TierQuotasConfig
  tierNames: string[]
  selectedTier: string
}>()

const emit = defineEmits<{
  'select-tier': [tierName: string]
}>()

const showMatrix = ref(true)

function getTierRuleEntries(tierName: string): { key: string; rule: TierQuotaRule }[] {
  const raw = props.tierQuotas?.[tierName]
  if (!raw || typeof raw !== 'object') return []
  const list: { key: string; rule: TierQuotaRule }[] = []
  for (const [k, v] of Object.entries(raw as TierQuotaTierConfig)) {
    if (k === 'default_limit' || k === 'default_token_limit') continue
    if (v && typeof v === 'object') {
      list.push({ key: k, rule: v as TierQuotaRule })
    }
  }
  return list
}

function getTierDefaultLimit(tierName: string): number {
  const raw = props.tierQuotas?.[tierName]
  if (raw && typeof raw === 'object') {
    return Number((raw as TierQuotaTierConfig).default_limit ?? 20)
  }
  return 20
}
</script>

<template>
  <div class="border border-gray-200/80 rounded-2xl overflow-hidden bg-gray-50/50">
    <button
      type="button"
      class="w-full px-4 py-3 flex items-center justify-between text-xs font-bold text-gray-800 hover:bg-gray-100/70 transition-colors cursor-pointer"
      @click="showMatrix = !showMatrix"
    >
      <span class="flex items-center gap-2">
        <Table2 class="w-4 h-4 text-brand-600" />
        <span>全订阅层级每日额度总览（次数 / Token 任一耗尽即触发调度分流）</span>
      </span>
      <component
        :is="showMatrix ? ChevronDown : ChevronRight"
        class="w-4 h-4 text-gray-400"
      />
    </button>

    <div
      v-if="showMatrix"
      class="border-t border-gray-200/70 overflow-x-auto bg-white"
    >
      <table class="w-full text-left text-xs border-collapse">
        <thead>
          <tr class="bg-gray-50/80 border-b border-gray-100 text-[11px] font-semibold text-gray-500">
            <th class="py-2.5 px-3">
              订阅层级
            </th>
            <th class="py-2.5 px-3">
              已配置模型规则（按优先级顺序）
            </th>
            <th class="py-2.5 px-3 text-right">
              默认额度
            </th>
          </tr>
        </thead>
        <tbody class="divide-y divide-gray-100 font-mono text-[11px]">
          <tr
            v-for="tName in tierNames"
            :key="tName"
            class="hover:bg-brand-50/30 cursor-pointer transition-colors"
            :class="{ 'bg-brand-50/50': selectedTier === tName }"
            @click="emit('select-tier', tName)"
          >
            <td class="py-2.5 px-3 font-bold text-gray-900 whitespace-nowrap">
              <span
                class="px-2 py-0.5 rounded-full text-[11px] border"
                :class="[
                  tName.startsWith('Ultra') ? 'bg-purple-50 text-purple-800 border-purple-200' :
                  tName === 'Pro' ? 'bg-amber-50 text-amber-800 border-amber-200' :
                  tName === 'Plus' ? 'bg-emerald-50 text-emerald-800 border-emerald-200' :
                  'bg-gray-100 text-gray-700 border-gray-200',
                ]"
              >
                {{ tName }}
              </span>
            </td>
            <td class="py-2.5 px-3">
              <div class="flex flex-wrap gap-1.5">
                <span
                  v-for="entry in getTierRuleEntries(tName)"
                  :key="entry.key"
                  class="inline-flex items-center gap-1 px-2 py-0.5 rounded-lg bg-gray-50 border border-gray-200 text-gray-700"
                >
                  <span class="font-semibold text-gray-900">{{ entry.key }}:</span>
                  <span>{{ entry.rule.daily_limit }}次</span>
                  <span
                    v-if="entry.rule.daily_token_limit"
                    class="text-brand-700"
                  >/ {{ formatTokenCount(entry.rule.daily_token_limit) }}</span>
                </span>
                <span
                  v-if="!getTierRuleEntries(tName).length"
                  class="text-gray-400 italic"
                >
                  仅使用默认额度
                </span>
              </div>
            </td>
            <td class="py-2.5 px-3 text-right text-gray-600 whitespace-nowrap">
              {{ getTierDefaultLimit(tName) }} 次
            </td>
          </tr>
        </tbody>
      </table>
    </div>
  </div>
</template>
