<script setup lang="ts">
import { Folder } from 'lucide-vue-next'

defineProps<{
  groups: string[]
  selectedGroup: string
  totalCount: number
}>()

const emit = defineEmits<{
  'update:selectedGroup': [group: string]
}>()
</script>

<template>
  <div class="flex items-center justify-between border-b border-gray-200 pb-2 gap-2 flex-wrap">
    <div class="flex items-center gap-1.5 flex-wrap">
      <button
        type="button"
        class="px-3 py-1 rounded-lg text-xs font-medium transition-colors cursor-pointer"
        :class="[
          selectedGroup === 'ALL'
            ? 'bg-gray-900 text-white shadow-2xs'
            : 'text-gray-600 hover:bg-gray-100',
        ]"
        @click="emit('update:selectedGroup', 'ALL')"
      >
        全部分组 ({{ totalCount }})
      </button>

      <button
        v-for="grp in groups"
        :key="grp"
        type="button"
        class="px-3 py-1 rounded-lg text-xs font-medium transition-colors cursor-pointer flex items-center gap-1"
        :class="[
          selectedGroup === grp
            ? 'bg-brand-600 text-white shadow-2xs'
            : 'text-gray-600 hover:bg-gray-100 bg-white border border-gray-200/80',
        ]"
        @click="emit('update:selectedGroup', grp)"
      >
        <Folder class="w-3 h-3 opacity-70" />
        <span>{{ grp }}</span>
      </button>
    </div>
  </div>
</template>
