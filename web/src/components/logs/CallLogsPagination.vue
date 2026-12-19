<script setup lang="ts">
import Button from '@/components/ui/Button.vue'
import { ChevronLeft, ChevronRight } from 'lucide-vue-next'

defineProps<{
  total: number
  currentPage: number
  totalPages: number
}>()

const emit = defineEmits<{
  prev: []
  next: []
}>()
</script>

<template>
  <div
    v-if="total > 0"
    class="px-4 py-3 border-t border-gray-100 flex items-center justify-between text-xs text-gray-500"
  >
    <span>
      共 {{ total }} 条记录 · 第 {{ currentPage }} / {{ totalPages }} 页
    </span>
    <div class="flex items-center gap-1.5">
      <Button
        variant="secondary"
        size="sm"
        :disabled="currentPage <= 1"
        @click="emit('prev')"
      >
        <ChevronLeft class="w-3.5 h-3.5" />
        <span>上一页</span>
      </Button>
      <Button
        variant="secondary"
        size="sm"
        :disabled="currentPage >= totalPages"
        @click="emit('next')"
      >
        <span>下一页</span>
        <ChevronRight class="w-3.5 h-3.5" />
      </Button>
    </div>
  </div>
</template>
