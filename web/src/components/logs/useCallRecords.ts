import { ref, computed, watch, onMounted, onUnmounted } from 'vue'
import { systemApi } from '@/api/system.ts'
import type { CallRecordsResponse } from '@/types/system.ts'
import { useConfirm } from '@/composables/useConfirm.ts'
import { usePolling } from '@/composables/usePolling.ts'
import { useToastStore } from '@/stores/toast.ts'

export type CallRecordStatusFilter = 'all' | 'success' | 'rate_limited' | 'error'

export function useCallRecords(pageSize = 50) {
  const toast = useToastStore()
  const { confirm } = useConfirm()

  const loading = ref(false)
  const clearing = ref(false)
  const autoRefresh = ref(true)
  const statusFilter = ref<CallRecordStatusFilter>('all')
  const modelFilter = ref('')
  const accountFilter = ref('')
  const searchQuery = ref('')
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

  function toggleExpand(id: string) {
    expandedIds.value[id] = !expandedIds.value[id]
  }

  let fetchSeq = 0
  let fetchController: AbortController | null = null

  async function fetchRecords(resetPage = false) {
    if (resetPage) {
      currentPage.value = 1
    }
    const seq = ++fetchSeq
    if (fetchController) {
      fetchController.abort()
    }
    const controller = new AbortController()
    fetchController = controller
    loading.value = true
    try {
      const offset = (currentPage.value - 1) * pageSize
      const res = await systemApi.getCallRecords(
        {
          limit: pageSize,
          offset,
          status: statusFilter.value,
          model: modelFilter.value || undefined,
          account_id: accountFilter.value || undefined,
          search: searchQuery.value.trim() || undefined,
        },
        { signal: controller.signal },
      )
      if (seq !== fetchSeq) return
      data.value = res
    } catch (err: unknown) {
      if (seq !== fetchSeq) return
      if (err instanceof DOMException && err.name === 'AbortError') return
      const msg = err instanceof Error ? err.message : '加载调用记录失败'
      toast.error(msg)
    } finally {
      if (seq === fetchSeq) {
        loading.value = false
      }
    }
  }

  async function handleClear() {
    if (
      !(await confirm({
        title: '清空调用记录',
        message: '确定要清空所有已保存的 API 调用历史记录吗？此操作不可恢复。',
        confirmText: '清空记录',
        variant: 'danger',
      }))
    ) {
      return
    }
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

  usePolling(
    async () => {
      if (autoRefresh.value) {
        await fetchRecords()
      }
    },
    10000,
    { immediate: false },
  )

  onMounted(() => {
    fetchRecords()
  })

  onUnmounted(() => {
    if (searchDebounceTimer) {
      clearTimeout(searchDebounceTimer)
      searchDebounceTimer = null
    }
    if (fetchController) {
      fetchController.abort()
      fetchController = null
    }
  })

  return {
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
  }
}
