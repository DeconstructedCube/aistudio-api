<script setup lang="ts">
import CallRecordRow from '@/components/logs/CallRecordRow.vue'
import CallLogsSummaryCards from '@/components/logs/CallLogsSummaryCards.vue'
import CallLogsToolbar from '@/components/logs/CallLogsToolbar.vue'
import CallLogsPagination from '@/components/logs/CallLogsPagination.vue'
import { useCallRecords } from '@/components/logs/useCallRecords.ts'

const {
  loading,
  clearing,
  autoRefresh,
  statusFilter,
  modelFilter,
  accountFilter,
  searchQuery,
  currentPage,
  totalPages,
  expandedIds,
  data,
  toggleExpand,
  fetchRecords,
  handleClear,
  prevPage,
  nextPage,
} = useCallRecords()
</script>

<template>
  <div class="space-y-6">
    <CallLogsSummaryCards :summary="data.summary" />

    <CallLogsToolbar
      v-model:status-filter="statusFilter"
      v-model:model-filter="modelFilter"
      v-model:account-filter="accountFilter"
      v-model:search-query="searchQuery"
      v-model:auto-refresh="autoRefresh"
      :loading="loading"
      :clearing="clearing"
      :total="data.total"
      :models="data.models"
      :accounts="data.accounts"
      @refresh="fetchRecords()"
      @clear="handleClear"
    />

    <!-- Records Table -->
    <div class="bg-white border border-gray-200/80 rounded-2xl shadow-xs overflow-hidden">
      <div class="overflow-x-auto">
        <table class="w-full text-left border-collapse text-sm">
          <thead>
            <tr class="bg-gray-50/70 border-b border-gray-100 text-xs font-semibold text-gray-500 uppercase tracking-wider">
              <th class="py-3 px-3 w-8" />
              <th class="py-3 px-3">
                时间
              </th>
              <th class="py-3 px-3">
                状态
              </th>
              <th class="py-3 px-3">
                模型 / 接口
              </th>
              <th class="py-3 px-3">
                账号
              </th>
              <th class="py-3 px-3 text-right">
                Tokens
              </th>
              <th class="py-3 px-3 text-right">
                耗时
              </th>
              <th class="py-3 px-4">
                摘要 / 错误原因
              </th>
            </tr>
          </thead>
          <tbody class="divide-y divide-gray-100 text-xs font-mono">
            <CallRecordRow
              v-for="rec in data.items"
              :key="rec.id"
              :record="rec"
              :expanded="Boolean(expandedIds[rec.id])"
              @toggle="toggleExpand(rec.id)"
            />

            <tr v-if="!data.items.length">
              <td
                colspan="8"
                class="py-14 text-center text-gray-400 text-xs font-sans"
              >
                {{ loading ? '正在加载调用记录...' : '暂无符合条件的调用记录' }}
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      <CallLogsPagination
        :total="data.total"
        :current-page="currentPage"
        :total-pages="totalPages"
        @prev="prevPage"
        @next="nextPage"
      />
    </div>
  </div>
</template>
