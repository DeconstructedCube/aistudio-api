<script setup lang="ts">
import { ref, computed, watch, onMounted } from 'vue'
import { systemApi } from '@/api/system.ts'
import type { CallRecordItem, CallRecordsResponse } from '@/types/system.ts'
import { usePolling } from '@/composables/usePolling.ts'
import { useToastStore } from '@/stores/toast.ts'
import StatCard from '@/components/ui/StatCard.vue'
import Badge from '@/components/ui/Badge.vue'
import Button from '@/components/ui/Button.vue'
import { formatCooldown, formatDate, formatDurationMs, formatTokenCount } from '@/utils/format.ts'
import {
  ScrollText,
  RefreshCw,
  Trash2,
  Search,
  ChevronDown,
  ChevronRight,
  CheckCircle2,
  AlertTriangle,
  XCircle,
  Clock,
  Cpu,
  ChevronLeft,
} from 'lucide-vue-next'

const toast = useToastStore()

const loading = ref(false)
const clearing = ref(false)
const autoRefresh = ref(true)
const statusFilter = ref<'all' | 'success' | 'rate_limited' | 'error'>('all')
const modelFilter = ref('')
const accountFilter = ref('')
const searchQuery = ref('')
const pageSize = 50
const currentPage = ref(1)
const expandedIds = ref<Record<string, boolean>>({})

const data = ref<CallRecordsResponse>({
  total: 0,
  limit: pageSize,
  offset: 0,
  items: [],
  summary: {
    total: 0,
    success: 0,
    rate_limited: 0,
    error: 0,
    total_tokens: 0,
    avg_duration_ms: 0,
    avg_ttft_ms: null,
  },
  models: [],
  accounts: [],
})

const totalPages = computed(() => Math.max(1, Math.ceil((data.value.total || 0) / pageSize)))

const successRateDisplay = computed(() => {
  const total = data.value.summary.total
  if (!total) return '0%'
  return `${((data.value.summary.success / total) * 100).toFixed(1)}%`
})

function toggleExpand(id: string) {
  expandedIds.value[id] = !expandedIds.value[id]
}

async function fetchRecords(resetPage = false) {
  if (resetPage) {
    currentPage.value = 1
  }
  loading.value = true
  try {
    const offset = (currentPage.value - 1) * pageSize
    data.value = await systemApi.getCallRecords({
      limit: pageSize,
      offset,
      status: statusFilter.value,
      model: modelFilter.value || undefined,
      account_id: accountFilter.value || undefined,
      search: searchQuery.value.trim() || undefined,
    })
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : '加载调用记录失败'
    toast.error(msg)
  } finally {
    loading.value = false
  }
}

async function handleClear() {
  clearing.value = true
  try {
    const res = await systemApi.clearCallRecords()
    toast.success(`已清空 ${res.cleared} 条调用记录`)
    expandedIds.value = {}
    await fetchRecords(true)
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : '清空失败'
    toast.error(msg)
  } finally {
    clearing.value = false
  }
}

function prevPage() {
  if (currentPage.value > 1) {
    currentPage.value -= 1
    fetchRecords()
  }
}

function nextPage() {
  if (currentPage.value < totalPages.value) {
    currentPage.value += 1
    fetchRecords()
  }
}

watch([statusFilter, modelFilter, accountFilter], () => {
  fetchRecords(true)
})

let searchDebounceTimer: ReturnType<typeof setTimeout> | null = null
watch(searchQuery, () => {
  if (searchDebounceTimer) clearTimeout(searchDebounceTimer)
  searchDebounceTimer = setTimeout(() => {
    fetchRecords(true)
  }, 250)
})

usePolling(async () => {
  if (autoRefresh.value) {
    await fetchRecords()
  }
}, 10000, false)

onMounted(() => {
  fetchRecords()
})

function statusLabel(rec: CallRecordItem): string {
  if (rec.status === 'success') return `成功 ${rec.http_status}`
  if (rec.status === 'rate_limited') {
    let dimPrefix = '429'
    if (rec.dimension === 'token') {
      dimPrefix = rec.limit_unit === 'day' ? '429 TPD' : '429 TPM'
    } else if (rec.dimension === 'request') {
      dimPrefix = rec.limit_unit === 'day' ? '429 RPD' : '429 RPM'
    }
    return rec.cooldown_seconds
      ? `${dimPrefix} (${formatCooldown(rec.cooldown_seconds)})`
      : `${dimPrefix} 限流`
  }
  return `错误 ${rec.http_status}`
}
</script>

<template>
  <div class="space-y-6">
    <!-- Top Summary Cards -->
    <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
      <StatCard
        label="筛选记录数"
        :value="data.summary.total"
        :sub-value="`成功率 ${successRateDisplay}`"
        color="default"
      >
        <template #icon>
          <ScrollText class="w-4 h-4 text-brand-600" />
        </template>
      </StatCard>

      <StatCard
        label="成功 / 429 限流"
        :value="`${data.summary.success} / ${data.summary.rate_limited}`"
        :sub-value="`错误 ${data.summary.error} 次`"
        :color="data.summary.rate_limited > 0 ? 'amber' : 'green'"
      >
        <template #icon>
          <AlertTriangle class="w-4 h-4 text-amber-500" />
        </template>
      </StatCard>

      <StatCard
        label="平均耗时"
        :value="formatDurationMs(data.summary.avg_duration_ms)"
        :sub-value="data.summary.avg_ttft_ms ? `平均首字 ${formatDurationMs(data.summary.avg_ttft_ms)}` : undefined"
        color="default"
      >
        <template #icon>
          <Clock class="w-4 h-4 text-blue-600" />
        </template>
      </StatCard>

      <StatCard
        label="累计 Tokens"
        :value="formatTokenCount(data.summary.total_tokens)"
        :sub-value="`${data.summary.total_tokens.toLocaleString()} tokens`"
        color="default"
      >
        <template #icon>
          <Cpu class="w-4 h-4 text-purple-600" />
        </template>
      </StatCard>
    </div>

    <!-- Filter & Toolbar Card -->
    <div class="bg-white border border-gray-200/80 rounded-2xl shadow-xs p-4 space-y-3">
      <div class="flex flex-col lg:flex-row lg:items-center justify-between gap-3">
        <!-- Status Filter Pills -->
        <div class="flex items-center gap-1.5 flex-wrap">
          <button
            v-for="opt in [
              { key: 'all', label: '全部' },
              { key: 'success', label: '成功' },
              { key: 'rate_limited', label: '429 限流' },
              { key: 'error', label: '错误' },
            ]"
            :key="opt.key"
            type="button"
            class="px-3 py-1.5 rounded-xl text-xs font-medium transition-colors cursor-pointer"
            :class="
              statusFilter === opt.key
                ? 'bg-brand-600 text-white shadow-2xs'
                : 'bg-gray-100 text-gray-600 hover:bg-gray-200/80'
            "
            @click="statusFilter = opt.key as typeof statusFilter"
          >
            {{ opt.label }}
          </button>
        </div>

        <!-- Actions -->
        <div class="flex items-center gap-2 flex-wrap">
          <label class="inline-flex items-center gap-1.5 text-xs text-gray-600 px-2 py-1 rounded-lg bg-gray-50 border border-gray-200 cursor-pointer select-none">
            <input
              v-model="autoRefresh"
              type="checkbox"
              class="rounded border-gray-300 text-brand-600 focus:ring-brand-500"
            >
            <span>自动刷新</span>
          </label>

          <Button
            variant="secondary"
            size="sm"
            :loading="loading"
            @click="fetchRecords()"
          >
            <RefreshCw class="w-3.5 h-3.5" />
            <span>刷新</span>
          </Button>

          <Button
            variant="danger"
            size="sm"
            :loading="clearing"
            :disabled="data.total === 0"
            @click="handleClear"
          >
            <Trash2 class="w-3.5 h-3.5" />
            <span>清空记录</span>
          </Button>
        </div>
      </div>

      <!-- Secondary Filters: Model, Account, Keyword -->
      <div class="grid grid-cols-1 sm:grid-cols-3 gap-2.5">
        <select
          v-model="modelFilter"
          class="px-3 py-2 text-xs rounded-xl border border-gray-200 bg-gray-50/60 text-gray-700 focus:outline-none focus:ring-2 focus:ring-brand-500/20 focus:border-brand-400"
        >
          <option value="">
            全部模型
          </option>
          <option
            v-for="m in data.models"
            :key="m"
            :value="m"
          >
            {{ m }}
          </option>
        </select>

        <select
          v-model="accountFilter"
          class="px-3 py-2 text-xs rounded-xl border border-gray-200 bg-gray-50/60 text-gray-700 focus:outline-none focus:ring-2 focus:ring-brand-500/20 focus:border-brand-400"
        >
          <option value="">
            全部账号
          </option>
          <option
            v-for="acc in data.accounts"
            :key="acc.id"
            :value="acc.id"
          >
            {{ acc.name }}{{ acc.auth_user ? ` (u/${acc.auth_user})` : '' }}
          </option>
        </select>

        <div class="relative">
          <Search class="w-3.5 h-3.5 text-gray-400 absolute left-3 top-1/2 -translate-y-1/2 pointer-events-none" />
          <input
            v-model="searchQuery"
            type="text"
            placeholder="搜索模型、账号或报错详情..."
            class="w-full pl-8 pr-3 py-2 text-xs rounded-xl border border-gray-200 bg-gray-50/60 text-gray-700 focus:outline-none focus:ring-2 focus:ring-brand-500/20 focus:border-brand-400"
          >
        </div>
      </div>
    </div>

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
            <template
              v-for="rec in data.items"
              :key="rec.id"
            >
              <tr
                class="hover:bg-gray-50/80 transition-colors cursor-pointer"
                :class="{
                  'bg-rose-50/30': rec.status === 'rate_limited' || rec.status === 'error',
                }"
                @click="toggleExpand(rec.id)"
              >
                <td class="py-3 px-3 text-center text-gray-400">
                  <ChevronDown
                    v-if="expandedIds[rec.id]"
                    class="w-3.5 h-3.5 inline"
                  />
                  <ChevronRight
                    v-else
                    class="w-3.5 h-3.5 inline"
                  />
                </td>
                <td class="py-3 px-3 text-gray-600 whitespace-nowrap">
                  {{ formatDate(rec.timestamp, { withSeconds: true }) }}
                </td>
                <td class="py-3 px-3 whitespace-nowrap">
                  <Badge
                    :variant="rec.status === 'success' ? 'green' : rec.status === 'rate_limited' ? 'amber' : 'red'"
                    size="sm"
                  >
                    <span class="inline-flex items-center gap-1">
                      <CheckCircle2
                        v-if="rec.status === 'success'"
                        class="w-3 h-3"
                      />
                      <AlertTriangle
                        v-else-if="rec.status === 'rate_limited'"
                        class="w-3 h-3"
                      />
                      <XCircle
                        v-else
                        class="w-3 h-3"
                      />
                      <span>{{ statusLabel(rec) }}</span>
                    </span>
                  </Badge>
                </td>
                <td class="py-3 px-3">
                  <div class="font-semibold text-gray-900">
                    {{ rec.model || '-' }}
                  </div>
                  <div class="text-[10px] text-gray-400">
                    {{ rec.endpoint }}{{ rec.stream ? ' · SSE' : '' }}
                  </div>
                </td>
                <td class="py-3 px-3">
                  <div
                    v-if="rec.account_name || rec.account_id"
                    class="text-gray-800 font-sans font-medium truncate max-w-[180px]"
                    :title="rec.account_id"
                  >
                    {{ rec.account_name || rec.account_id }}
                  </div>
                  <div
                    v-if="rec.account_id"
                    class="text-[10px] text-gray-400 flex items-center gap-1.5"
                  >
                    <span v-if="rec.auth_user">u/{{ rec.auth_user }}</span>
                    <span
                      v-if="rec.tier"
                      class="px-1 rounded bg-gray-100 text-gray-600"
                    >{{ rec.tier }}</span>
                  </div>
                  <span
                    v-else
                    class="text-gray-400"
                  >-</span>
                </td>
                <td class="py-3 px-3 text-right whitespace-nowrap text-gray-700">
                  <span v-if="rec.total_tokens > 0">
                    {{ rec.prompt_tokens.toLocaleString() }} / {{ rec.completion_tokens.toLocaleString() }}
                  </span>
                  <span
                    v-else
                    class="text-gray-400"
                  >-</span>
                </td>
                <td class="py-3 px-3 text-right whitespace-nowrap text-gray-600">
                  <div>{{ formatDurationMs(rec.duration_ms) }}</div>
                  <div
                    v-if="rec.ttft_ms"
                    class="text-[10px] text-gray-400"
                  >
                    TTFT {{ formatDurationMs(rec.ttft_ms) }}
                  </div>
                </td>
                <td class="py-3 px-4 max-w-[260px]">
                  <div
                    v-if="rec.error_message"
                    class="text-rose-700 truncate font-sans"
                    :title="rec.error_message"
                  >
                    {{ rec.error_message }}
                  </div>
                  <div
                    v-else-if="rec.finish_reason"
                    class="text-gray-500"
                  >
                    {{ rec.finish_reason }}
                  </div>
                  <span
                    v-else
                    class="text-gray-400"
                  >-</span>
                </td>
              </tr>

              <!-- Expanded Detail Row -->
              <tr
                v-if="expandedIds[rec.id]"
                class="bg-gray-50/70"
              >
                <td
                  colspan="8"
                  class="px-6 py-3"
                >
                  <div class="bg-white rounded-xl border border-gray-200 p-3.5 text-xs space-y-2">
                    <div class="grid grid-cols-2 sm:grid-cols-4 gap-3 font-mono text-[11px]">
                      <div>
                        <span class="text-gray-400 block">记录 ID</span>
                        <span class="text-gray-800">{{ rec.id }}</span>
                      </div>
                      <div>
                        <span class="text-gray-400 block">账号 ID</span>
                        <span class="text-gray-800">{{ rec.account_id || '-' }}</span>
                      </div>
                      <div>
                        <span class="text-gray-400 block">Token 明细 (P/C/R/Cache)</span>
                        <span class="text-gray-800">
                          {{ rec.prompt_tokens }} / {{ rec.completion_tokens }} / {{ rec.reasoning_tokens }} / {{ rec.cached_tokens }}
                        </span>
                      </div>
                      <div>
                        <span class="text-gray-400 block">限流策略 / 冷却</span>
                        <span class="text-gray-800">
                          <template v-if="rec.cooldown_seconds">
                            禁用 {{ formatCooldown(rec.cooldown_seconds) }} ({{ rec.cooldown_seconds }}s)
                            <span v-if="rec.limit_unit"> · {{ rec.limit_unit }}</span>
                            <span v-if="rec.limit_value !== null && rec.limit_value !== undefined"> (limit={{ rec.limit_value }})</span>
                          </template>
                          <template v-else>
                            -
                          </template>
                        </span>
                      </div>
                    </div>

                    <div
                      v-if="rec.error_message"
                      class="pt-2 border-t border-gray-100"
                    >
                      <span class="text-[11px] font-semibold text-rose-700 block mb-1">上游完整返回 / 错误详情</span>
                      <pre class="text-[11px] text-rose-800 bg-rose-50/60 border border-rose-200/70 rounded-lg p-2.5 whitespace-pre-wrap break-all font-mono">{{ rec.error_message }}</pre>
                    </div>
                  </div>
                </td>
              </tr>
            </template>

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

      <!-- Pagination Footer -->
      <div
        v-if="data.total > 0"
        class="px-4 py-3 border-t border-gray-100 flex items-center justify-between text-xs text-gray-500"
      >
        <span>
          共 {{ data.total }} 条记录 · 第 {{ currentPage }} / {{ totalPages }} 页
        </span>
        <div class="flex items-center gap-1.5">
          <Button
            variant="secondary"
            size="sm"
            :disabled="currentPage <= 1"
            @click="prevPage"
          >
            <ChevronLeft class="w-3.5 h-3.5" />
            <span>上一页</span>
          </Button>
          <Button
            variant="secondary"
            size="sm"
            :disabled="currentPage >= totalPages"
            @click="nextPage"
          >
            <span>下一页</span>
            <ChevronRight class="w-3.5 h-3.5" />
          </Button>
        </div>
      </div>
    </div>
  </div>
</template>
