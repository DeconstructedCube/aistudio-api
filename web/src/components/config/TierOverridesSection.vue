<script setup lang="ts">
import { ref } from 'vue'
import type { TierQuotaOverrideObject, TierQuotaOverrideValue } from './types.ts'
import FieldHelpTip from './FieldHelpTip.vue'
import Button from '@/components/ui/Button.vue'
import { formatTokenCount } from '@/utils/format.ts'
import { Plus, Trash2 } from 'lucide-vue-next'

defineProps<{
  overrides: [string, TierQuotaOverrideValue][]
}>()

const emit = defineEmits<{
  add: [modelId: string]
  update: [modelId: string, field: 'daily_limit' | 'daily_token_limit', val: string]
  delete: [modelId: string]
}>()

const newOverrideModel = ref('')

function handleAdd() {
  const modelId = newOverrideModel.value.trim().toLowerCase().replace(/^models\//, '')
  if (!modelId) return
  emit('add', modelId)
  newOverrideModel.value = ''
}

function normalizeOverride(val: TierQuotaOverrideValue): TierQuotaOverrideObject {
  if (typeof val === 'number') {
    return { daily_limit: val }
  }
  return { ...val }
}
</script>

<template>
  <div class="pt-2 border-t border-gray-100 space-y-4">
    <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-3">
      <div class="flex items-center gap-2">
        <h4 class="text-xs font-bold text-gray-900">
          单模型精确额度覆盖 (tier_quotas.overrides)
        </h4>
        <FieldHelpTip schema-key="quota.overrides" />
      </div>

      <div class="flex items-center gap-2">
        <input
          v-model="newOverrideModel"
          type="text"
          placeholder="例如: gemini-3.1-pro-preview"
          class="px-3 py-1.5 bg-gray-50 border border-gray-200 rounded-xl text-xs font-mono outline-none focus:bg-white focus:border-brand-500"
          @keydown.enter.prevent="handleAdd"
        >
        <Button
          variant="primary"
          size="sm"
          :disabled="!newOverrideModel.trim()"
          @click="handleAdd"
        >
          <Plus class="w-3.5 h-3.5" />
          <span>添加覆盖</span>
        </Button>
      </div>
    </div>

    <div
      v-if="overrides.length"
      class="grid grid-cols-1 md:grid-cols-2 gap-3"
    >
      <div
        v-for="[modelId, ovVal] in overrides"
        :key="modelId"
        class="p-3.5 bg-white border border-gray-200/90 rounded-xl space-y-3 shadow-2xs"
      >
        <div class="flex items-center justify-between gap-2">
          <span class="font-mono text-xs font-bold text-brand-700 bg-brand-50 px-2 py-0.5 rounded border border-brand-200/60 truncate">
            {{ modelId }}
          </span>
          <button
            type="button"
            class="p-1 text-gray-400 hover:text-rose-600 hover:bg-rose-50 rounded-lg transition-colors cursor-pointer"
            title="删除此覆盖"
            @click="emit('delete', modelId)"
          >
            <Trash2 class="w-3.5 h-3.5" />
          </button>
        </div>

        <div class="grid grid-cols-2 gap-2.5">
          <div class="space-y-1">
            <label class="text-[11px] font-semibold text-gray-600">每日次数</label>
            <input
              type="number"
              min="1"
              :value="normalizeOverride(ovVal).daily_limit ?? ''"
              placeholder="继承层级"
              class="w-full px-2.5 py-1.5 bg-gray-50 border border-gray-200 rounded-lg text-xs font-mono outline-none focus:bg-white focus:border-brand-500"
              @input="emit('update', modelId, 'daily_limit', ($event.target as HTMLInputElement).value)"
            >
          </div>
          <div class="space-y-1">
            <label class="text-[11px] font-semibold text-gray-600">
              每日 Token ({{ normalizeOverride(ovVal).daily_token_limit ? formatTokenCount(normalizeOverride(ovVal).daily_token_limit) : '继承/不限' }})
            </label>
            <input
              type="number"
              min="1"
              :value="normalizeOverride(ovVal).daily_token_limit ?? ''"
              placeholder="留空不限"
              class="w-full px-2.5 py-1.5 bg-gray-50 border border-gray-200 rounded-lg text-xs font-mono outline-none focus:bg-white focus:border-brand-500"
              @input="emit('update', modelId, 'daily_token_limit', ($event.target as HTMLInputElement).value)"
            >
          </div>
        </div>
      </div>
    </div>

    <div
      v-else
      class="p-6 text-center text-gray-400 text-xs border border-dashed border-gray-200 rounded-2xl bg-gray-50/40"
    >
      暂无单模型跨层级额度覆盖，全部模型按上方各订阅层级规则匹配。
    </div>
  </div>
</template>
