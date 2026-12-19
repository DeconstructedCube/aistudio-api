<script setup lang="ts">
import type { CallRecordsAccountOption } from '@/types/system.ts'
import type { CallRecordStatusFilter } from './useCallRecords.ts'
import Button from '@/components/ui/Button.vue'
import { RefreshCw, Trash2, Search } from 'lucide-vue-next'

defineProps<{
  statusFilter: CallRecordStatusFilter
  modelFilter: string
  accountFilter: string
  searchQuery: string
  autoRefresh: boolean
  loading: boolean
  clearing: boolean
  total: number
  models: string[]
  accounts: CallRecordsAccountOption[]
}>()

const emit = defineEmits<{
  'update:statusFilter': [val: CallRecordStatusFilter]
  'update:modelFilter': [val: string]
  'update:accountFilter': [val: string]
  'update:searchQuery': [val: string]
  'update:autoRefresh': [val: boolean]
  refresh: []
  clear: []
}>()

const statusOptions: Array<{ key: CallRecordStatusFilter; label: string }> = [
  { key: 'all', label: '全部' },
  { key: 'success', label: '成功' },
  { key: 'rate_limited', label: '429 限流' },
  { key: 'error', label: '错误' },
]
</script>

<template>
  <div class="bg-white border border-gray-200/80 rounded-2xl shadow-xs p-4 space-y-3">
    <div class="flex flex-col lg:flex-row lg:items-center justify-between gap-3">
      <!-- Status Filter Pills -->
      <div class="flex items-center gap-1.5 flex-wrap">
        <button
          v-for="opt in statusOptions"
          :key="opt.key"
          type="button"
          class="px-3 py-1.5 rounded-xl text-xs font-medium transition-colors cursor-pointer"
          :class="
            statusFilter === opt.key
              ? 'bg-brand-600 text-white shadow-2xs'
              : 'bg-gray-100 text-gray-600 hover:bg-gray-200/80'
          "
          @click="emit('update:statusFilter', opt.key)"
        >
          {{ opt.label }}
        </button>
      </div>

      <!-- Actions -->
      <div class="flex items-center gap-2 flex-wrap">
        <label class="inline-flex items-center gap-1.5 text-xs text-gray-600 px-2 py-1 rounded-lg bg-gray-50 border border-gray-200 cursor-pointer select-none">
          <input
            :checked="autoRefresh"
            type="checkbox"
            class="rounded border-gray-300 text-brand-600 focus:ring-brand-500"
            @change="emit('update:autoRefresh', ($event.target as HTMLInputElement).checked)"
          >
          <span>自动刷新</span>
        </label>

        <Button
          variant="secondary"
          size="sm"
          :loading="loading"
          @click="emit('refresh')"
        >
          <RefreshCw class="w-3.5 h-3.5" />
          <span>刷新</span>
        </Button>

        <Button
          variant="danger"
          size="sm"
          :loading="clearing"
          :disabled="total === 0"
          @click="emit('clear')"
        >
          <Trash2 class="w-3.5 h-3.5" />
          <span>清空记录</span>
        </Button>
      </div>
    </div>

    <!-- Secondary Filters: Model, Account, Keyword -->
    <div class="grid grid-cols-1 sm:grid-cols-3 gap-2.5">
      <select
        :value="modelFilter"
        class="px-3 py-2 text-xs rounded-xl border border-gray-200 bg-gray-50/60 text-gray-700 focus:outline-none focus:ring-2 focus:ring-brand-500/20 focus:border-brand-400"
        @change="emit('update:modelFilter', ($event.target as HTMLSelectElement).value)"
      >
        <option value="">
          全部模型
        </option>
        <option
          v-for="m in models"
          :key="m"
          :value="m"
        >
          {{ m }}
        </option>
      </select>

      <select
        :value="accountFilter"
        class="px-3 py-2 text-xs rounded-xl border border-gray-200 bg-gray-50/60 text-gray-700 focus:outline-none focus:ring-2 focus:ring-brand-500/20 focus:border-brand-400"
        @change="emit('update:accountFilter', ($event.target as HTMLSelectElement).value)"
      >
        <option value="">
          全部账号
        </option>
        <option
          v-for="acc in accounts"
          :key="acc.id"
          :value="acc.id"
        >
          {{ acc.name }}{{ acc.auth_user ? ` (u/${acc.auth_user})` : '' }}
        </option>
      </select>

      <div class="relative">
        <Search class="w-3.5 h-3.5 text-gray-400 absolute left-3 top-1/2 -translate-y-1/2 pointer-events-none" />
        <input
          :value="searchQuery"
          type="text"
          placeholder="搜索模型、账号或报错详情..."
          class="w-full pl-8 pr-3 py-2 text-xs rounded-xl border border-gray-200 bg-gray-50/60 text-gray-700 focus:outline-none focus:ring-2 focus:ring-brand-500/20 focus:border-brand-400"
          @input="emit('update:searchQuery', ($event.target as HTMLInputElement).value)"
        >
      </div>
    </div>
  </div>
</template>
