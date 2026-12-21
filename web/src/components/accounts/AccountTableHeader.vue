<script setup lang="ts">
import { Users, Search, Layers, Clock, Trash2 } from 'lucide-vue-next'

export type AccountStatusFilter = 'all' | 'ready' | 'limited' | 'expired'

defineProps<{
  groupCount: number
  accountCount: number
  forceExpandAllModels: boolean
  cleaningGhosts: boolean
  searchKeyword: string
  statusFilter: AccountStatusFilter
  hoursUntilPacificMidnight: string
}>()

const emit = defineEmits<{
  toggleAllModels: []
  expandAll: []
  collapseAll: []
  cleanupGhosts: []
  'update:searchKeyword': [val: string]
  'update:statusFilter': [val: AccountStatusFilter]
}>()

const filterOptions: Array<{ key: AccountStatusFilter; label: string; activeClass: string }> = [
  { key: 'all', label: '全部', activeClass: 'bg-white text-gray-900 font-semibold shadow-2xs' },
  { key: 'ready', label: '就绪', activeClass: 'bg-white text-emerald-700 font-semibold shadow-2xs' },
  { key: 'limited', label: '配额耗尽', activeClass: 'bg-white text-amber-700 font-semibold shadow-2xs' },
  { key: 'expired', label: '登录态失效', activeClass: 'bg-white text-rose-700 font-semibold shadow-2xs' },
]
</script>

<template>
  <div class="px-6 py-4 border-b border-gray-100 flex flex-col gap-3 bg-gray-50/40">
    <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-3">
      <div class="flex items-center gap-2">
        <Users class="w-4 h-4 text-brand-600" />
        <h3 class="font-semibold text-gray-900 text-sm">
          已配置账号
        </h3>
        <span class="text-xs font-mono text-gray-500 bg-white border border-gray-200 px-2.5 py-0.5 rounded-full ml-1">
          {{ groupCount }} 组会话 · {{ accountCount }} 个账号
        </span>
      </div>

      <div class="flex items-center gap-2 flex-wrap">
        <button
          type="button"
          class="px-2.5 py-1 text-xs font-medium text-gray-600 hover:text-gray-900 hover:bg-gray-100 rounded-lg transition-colors cursor-pointer flex items-center gap-1"
          title="一键展开或收起所有账号的模型独立调用统计"
          @click="emit('toggleAllModels')"
        >
          <Layers class="w-3.5 h-3.5 text-gray-500" />
          <span>{{ forceExpandAllModels ? '收起模型明细' : '展开模型明细' }}</span>
        </button>

        <button
          type="button"
          class="px-2.5 py-1 text-xs font-medium text-gray-600 hover:text-gray-900 hover:bg-gray-100 rounded-lg transition-colors cursor-pointer"
          @click="emit('expandAll')"
        >
          展开全部
        </button>
        <button
          type="button"
          class="px-2.5 py-1 text-xs font-medium text-gray-600 hover:text-gray-900 hover:bg-gray-100 rounded-lg transition-colors cursor-pointer"
          @click="emit('collapseAll')"
        >
          收起全部
        </button>

        <button
          type="button"
          class="px-2.5 py-1 text-xs font-medium text-gray-500 hover:text-rose-700 hover:bg-rose-50 rounded-lg transition-colors cursor-pointer flex items-center gap-1"
          title="清除已从存储中删除但残留在调度器中的无效幽灵状态"
          :disabled="cleaningGhosts"
          @click="emit('cleanupGhosts')"
        >
          <Trash2 class="w-3.5 h-3.5" />
          <span>{{ cleaningGhosts ? '清理中...' : '清理残留' }}</span>
        </button>
      </div>
    </div>

    <!-- Search, Status Filter & Quota Countdown Bar -->
    <div class="flex flex-col md:flex-row md:items-center justify-between gap-3 pt-2 border-t border-gray-200/60">
      <!-- Search Input & Status Pills -->
      <div class="flex items-center gap-2 flex-wrap flex-1 min-w-0">
        <div class="relative w-full sm:w-64">
          <Search class="w-3.5 h-3.5 text-gray-400 absolute left-3 top-1/2 -translate-y-1/2 pointer-events-none" />
          <input
            :value="searchKeyword"
            type="text"
            placeholder="搜索账号名、邮箱、u/0..."
            class="w-full pl-8 pr-3 py-1.5 bg-white border border-gray-200 rounded-xl text-xs outline-none focus:border-brand-500 focus:ring-2 focus:ring-brand-500/20 font-mono transition-all"
            @input="emit('update:searchKeyword', ($event.target as HTMLInputElement).value)"
          >
        </div>

        <!-- Status Filter Pills -->
        <div class="flex items-center bg-gray-100 p-0.5 rounded-xl text-xs font-medium">
          <button
            v-for="opt in filterOptions"
            :key="opt.key"
            type="button"
            class="px-2.5 py-1 rounded-lg transition-all cursor-pointer"
            :class="statusFilter === opt.key ? opt.activeClass : 'text-gray-500 hover:text-gray-900'"
            @click="emit('update:statusFilter', opt.key)"
          >
            {{ opt.label }}
          </button>
        </div>
      </div>

      <!-- Quota Reset Functional Info -->
      <div class="flex items-center gap-1.5 text-xs text-gray-500 font-mono shrink-0">
        <Clock class="w-3.5 h-3.5 text-gray-400" />
        <span>每日配额刷新 (00:00 PST): 还剩 {{ hoursUntilPacificMidnight }}</span>
      </div>
    </div>
  </div>
</template>
