<script setup lang="ts">
import type { AccountPreset } from '@/types/accounts.ts'
import { BookmarkPlus, SlidersHorizontal, Trash2 } from 'lucide-vue-next'

defineProps<{
  presets: AccountPreset[]
  applyingPresetId: string | null
}>()

const emit = defineEmits<{
  openSnapshotModal: []
  applyPreset: [presetId: string]
  deletePreset: [presetId: string, name: string]
}>()
</script>

<template>
  <div class="bg-white border border-gray-200/80 rounded-xl p-3 shadow-2xs space-y-2.5">
    <div class="flex items-center justify-between text-xs">
      <div class="flex items-center gap-1.5 font-medium text-gray-700">
        <SlidersHorizontal class="w-3.5 h-3.5 text-brand-600" />
        <span>账号预设</span>
      </div>
      <button
        type="button"
        class="inline-flex items-center gap-1 text-[11px] font-medium text-brand-600 hover:text-brand-700 bg-brand-50 hover:bg-brand-100/80 px-2 py-1 rounded-md transition-colors cursor-pointer"
        @click="emit('openSnapshotModal')"
      >
        <BookmarkPlus class="w-3 h-3" />
        <span>保存当前方案</span>
      </button>
    </div>

    <div class="flex items-center gap-1.5 flex-wrap">
      <div
        v-for="p in presets"
        :key="p.id"
        class="inline-flex items-center rounded-lg border text-xs font-medium transition-all"
        :class="[
          applyingPresetId === p.id
            ? 'bg-brand-100 border-brand-300 text-brand-800'
            : 'bg-gray-50 border-gray-200 text-gray-700 hover:bg-gray-100',
        ]"
      >
        <button
          type="button"
          class="px-2.5 py-1 cursor-pointer flex items-center gap-1"
          :title="p.description || p.name"
          :disabled="applyingPresetId !== null"
          @click="emit('applyPreset', p.id)"
        >
          <span>{{ p.name }}</span>
        </button>
        <button
          v-if="!p.is_system"
          type="button"
          class="pr-1.5 pl-0.5 py-1 text-gray-400 hover:text-rose-600 transition-colors cursor-pointer"
          title="删除此方案"
          @click.stop="emit('deletePreset', p.id, p.name)"
        >
          <Trash2 class="w-3 h-3" />
        </button>
      </div>
    </div>
  </div>
</template>
