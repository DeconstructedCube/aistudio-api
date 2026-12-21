<script setup lang="ts">
import { computed } from 'vue'
import { STANDARD_TIERS } from './constants.ts'
import Button from '@/components/ui/Button.vue'
import { Plus, Trash2, Copy } from 'lucide-vue-next'

const props = defineProps<{
  tierNames: string[]
  selectedTier: string
  copyTargetTier: string
  newTierName: string
}>()

const emit = defineEmits<{
  'select-tier': [tier: string]
  'update:copyTargetTier': [val: string]
  'update:newTierName': [val: string]
  copy: []
  add: []
  delete: [tier: string]
}>()

const copyTargetOptions = computed(() =>
  [...new Set([...STANDARD_TIERS, ...props.tierNames])].filter((t) => t !== props.selectedTier),
)

const canDeleteSelected = computed(
  () => !STANDARD_TIERS.includes(props.selectedTier) && props.tierNames.length > 1,
)
</script>

<template>
  <div class="flex flex-col lg:flex-row lg:items-center justify-between gap-3 border-b border-gray-100 pb-4">
    <div class="flex items-center gap-1.5 flex-wrap">
      <button
        v-for="tName in tierNames"
        :key="tName"
        type="button"
        class="px-3 py-1.5 rounded-xl text-xs font-mono font-semibold transition-all cursor-pointer border"
        :class="[
          selectedTier === tName
            ? 'bg-brand-600 text-white border-brand-600 shadow-xs'
            : 'bg-gray-50 text-gray-700 border-gray-200 hover:bg-gray-100',
        ]"
        @click="emit('select-tier', tName)"
      >
        {{ tName }}
      </button>
    </div>

    <div class="flex items-center gap-2 flex-wrap">
      <div class="flex items-center gap-1">
        <select
          :value="copyTargetTier"
          class="px-2.5 py-1.5 bg-gray-50 border border-gray-200 rounded-xl text-xs font-mono outline-none focus:border-brand-500"
          @change="emit('update:copyTargetTier', ($event.target as HTMLSelectElement).value)"
        >
          <option value="">
            复制当前配置到...
          </option>
          <option
            v-for="tOpt in copyTargetOptions"
            :key="tOpt"
            :value="tOpt"
          >
            {{ tOpt }}
          </option>
        </select>
        <Button
          v-if="copyTargetTier"
          variant="secondary"
          size="sm"
          @click="emit('copy')"
        >
          <Copy class="w-3.5 h-3.5" />
          <span>覆盖复制</span>
        </Button>
      </div>

      <div class="flex items-center gap-1">
        <input
          :value="newTierName"
          type="text"
          placeholder="新增层级名..."
          class="w-28 px-2.5 py-1.5 bg-gray-50 border border-gray-200 rounded-xl text-xs font-mono outline-none focus:bg-white focus:border-brand-500"
          @input="emit('update:newTierName', ($event.target as HTMLInputElement).value)"
          @keydown.enter.prevent="emit('add')"
        >
        <Button
          variant="secondary"
          size="sm"
          :disabled="!newTierName.trim()"
          @click="emit('add')"
        >
          <Plus class="w-3.5 h-3.5" />
          <span>新增层级</span>
        </Button>
      </div>

      <button
        v-if="canDeleteSelected"
        type="button"
        class="p-1.5 text-gray-400 hover:text-rose-600 hover:bg-rose-50 rounded-lg transition-colors cursor-pointer"
        title="删除当前自定义层级"
        @click="emit('delete', selectedTier)"
      >
        <Trash2 class="w-4 h-4" />
      </button>
    </div>
  </div>
</template>
