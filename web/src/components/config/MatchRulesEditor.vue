<script setup lang="ts">
import type { MatchRules } from './types.ts'
import ConfigTagList from './ConfigTagList.vue'
import FieldHelpTip from './FieldHelpTip.vue'
import { Layers } from 'lucide-vue-next'

withDefaults(
  defineProps<{
    contains?: string[]
    prefixes?: string[]
    exact?: string[]
    showHeader?: boolean
    title?: string
    containsLabel?: string
    prefixesLabel?: string
    exactLabel?: string
    containsDescription?: string
    prefixesDescription?: string
    exactDescription?: string
    containsPlaceholder?: string
    prefixesPlaceholder?: string
    exactPlaceholder?: string
  }>(),
  {
    contains: () => [],
    prefixes: () => [],
    exact: () => [],
    showHeader: false,
    title: '模型匹配规则',
    containsLabel: '包含关键词 (contains)',
    prefixesLabel: '前缀匹配 (prefixes)',
    exactLabel: '精确匹配 (exact)',
    containsDescription: '',
    prefixesDescription: '',
    exactDescription: '',
    containsPlaceholder: '输入关键词并按回车',
    prefixesPlaceholder: '输入前缀并按回车',
    exactPlaceholder: '输入完整模型名并按回车',
  },
)

const emit = defineEmits<{
  'update:field': [field: keyof MatchRules, tags: string[]]
}>()
</script>

<template>
  <div
    class="bg-gray-50/70 border border-gray-200/70 rounded-xl"
    :class="showHeader ? 'p-3.5 space-y-3' : 'p-3'"
  >
    <div
      v-if="showHeader"
      class="flex items-center justify-between"
    >
      <div class="flex items-center gap-2 text-xs font-bold text-gray-800">
        <Layers class="w-4 h-4 text-brand-600" />
        <span>{{ title }}</span>
      </div>
      <FieldHelpTip schema-key="match.rules" />
    </div>

    <div class="grid grid-cols-1 md:grid-cols-3 gap-3">
      <ConfigTagList
        :model-value="contains"
        :label="containsLabel"
        :description="containsDescription"
        :placeholder="containsPlaceholder"
        @update:model-value="emit('update:field', 'contains', $event as string[])"
      />
      <ConfigTagList
        :model-value="prefixes"
        :label="prefixesLabel"
        :description="prefixesDescription"
        :placeholder="prefixesPlaceholder"
        @update:model-value="emit('update:field', 'prefixes', $event as string[])"
      />
      <ConfigTagList
        :model-value="exact"
        :label="exactLabel"
        :description="exactDescription"
        :placeholder="exactPlaceholder"
        @update:model-value="emit('update:field', 'exact', $event as string[])"
      />
    </div>
  </div>
</template>
