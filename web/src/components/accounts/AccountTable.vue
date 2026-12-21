<script setup lang="ts">
import { ref, computed, toRef } from 'vue'
import type { AccountWithStats } from '@/types/accounts.ts'
import { useAccountsStore } from '@/stores/accounts.ts'
import { useSystemStore } from '@/stores/system.ts'
import { useConfirm } from '@/composables/useConfirm.ts'
import { useToastStore } from '@/stores/toast.ts'
import { systemApi } from '@/api/system.ts'
import { useCookieGroups, type CookieGroup } from './useCookieGroups.ts'
import { useCollapsedGroups } from './useCollapsedGroups.ts'
import { usePacificMidnightCountdown } from './usePacificMidnightCountdown.ts'
import AccountTableHeader, { type AccountStatusFilter } from './AccountTableHeader.vue'
import CookieGroupBlock from './CookieGroupBlock.vue'
import AccountRow from './AccountRow.vue'
import { Cookie } from 'lucide-vue-next'

const props = defineProps<{
  accounts: AccountWithStats[]
  activeId: string
}>()

const emit = defineEmits<{
  editName: [account: AccountWithStats]
}>()

const accountsStore = useAccountsStore()
const systemStore = useSystemStore()
const toast = useToastStore()
const { confirm } = useConfirm()

// 搜索与状态过滤
const searchKeyword = ref('')
const statusFilter = ref<AccountStatusFilter>('all')

function hasActiveCooldown(acc: AccountWithStats): boolean {
  const cds = acc.model_cooldowns || {}
  return Object.values(cds).some((sec) => Number(sec) > 0)
}

const filteredAccounts = computed<AccountWithStats[]>(() => {
  const kw = searchKeyword.value.trim().toLowerCase()
  return props.accounts.filter((acc) => {
    const isEnabled = acc.enabled !== false
    const inCooldown = hasActiveCooldown(acc)
    // 状态过滤（与 AccountRow 状态语义保持一致）
    if (statusFilter.value === 'expired') {
      if (!isEnabled || !acc.session_expired) return false
    } else if (statusFilter.value === 'limited') {
      if (!isEnabled || acc.session_expired || (acc.is_available !== false && !inCooldown)) return false
    } else if (statusFilter.value === 'ready') {
      if (!isEnabled || acc.session_expired || acc.is_available === false || inCooldown) return false
    }

    // 关键词过滤
    if (!kw) return true
    const inName = (acc.name || '').toLowerCase().includes(kw)
    const inEmail = (acc.email || '').toLowerCase().includes(kw)
    const inId = acc.id.toLowerCase().includes(kw)
    const inAuthUser = `u/${acc.auth_user}`.toLowerCase().includes(kw) || acc.auth_user === kw
    const inTier = (acc.tier || 'free').toLowerCase().includes(kw)
    return inName || inEmail || inId || inAuthUser || inTier
  })
})

const { cookieGroups } = useCookieGroups(filteredAccounts, toRef(props, 'activeId'))
const { isGroupCollapsed, toggleCookieGroup, expandAll, collapseAll } = useCollapsedGroups()
const { hoursUntilPacificMidnight } = usePacificMidnightCountdown()

// 全局展开/收起模型今日配额明细
const forceExpandAllModels = ref(false)

function toggleAllModels() {
  forceExpandAllModels.value = !forceExpandAllModels.value
}

function handleCollapseAll() {
  collapseAll(cookieGroups.value.map((g) => g.id))
}

// 清理幽灵残留状态
const cleaningGhosts = ref(false)

async function handleCleanupGhosts() {
  cleaningGhosts.value = true
  try {
    const res = await systemApi.cleanupGhosts()
    if (res.cleaned_count > 0) {
      toast.success(`已清理 ${res.cleaned_count} 个已删除账号的状态残留`)
    } else {
      toast.info('未发现幽灵状态残留，凭据库与调度器完全一致')
    }
    await accountsStore.fetchAll()
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : '清理失败'
    toast.error(msg)
  } finally {
    cleaningGhosts.value = false
  }
}

async function handleDeleteAccount(acc: AccountWithStats) {
  const name = acc.name || acc.email || acc.id
  if (await confirm({
    title: '删除子账号',
    message: `确定要删除子账号 "${name}" 吗？此操作不可逆。`,
    confirmText: '删除',
    variant: 'danger',
  })) {
    await accountsStore.deleteAccount(acc.id)
  }
}

async function handleDeleteCookieGroup(group: CookieGroup) {
  if (await confirm({
    title: '删除 Cookie 凭据组',
    message: `确定要删除该 Cookie 凭据及其关联的全部 ${group.accounts.length} 个子账号吗？`,
    confirmText: '删除全部',
    variant: 'danger',
  })) {
    await accountsStore.deleteCookieGroup(group.id)
  }
}

// 针对登录态失效或受阻账号执行重新验证（解除禁用并重新激活会话）
async function handleReverifyAccount(acc: AccountWithStats) {
  await systemStore.clearCooldown({ account_id: acc.id })
  await accountsStore.activateAccount(acc.id)
}

async function handleClearAccountCooldown(accountId: string) {
  await systemStore.clearCooldown({ account_id: accountId })
  await accountsStore.fetchAll()
}

async function handleClearModelCooldown(accountId: string, model: string) {
  await systemStore.clearCooldown({ account_id: accountId, model })
  await accountsStore.fetchAll()
}
</script>

<template>
  <div class="bg-white border border-gray-200/80 rounded-2xl shadow-xs overflow-hidden space-y-0">
    <AccountTableHeader
      v-model:search-keyword="searchKeyword"
      v-model:status-filter="statusFilter"
      :group-count="cookieGroups.length"
      :account-count="filteredAccounts.length"
      :force-expand-all-models="forceExpandAllModels"
      :cleaning-ghosts="cleaningGhosts"
      :hours-until-pacific-midnight="hoursUntilPacificMidnight"
      @toggle-all-models="toggleAllModels"
      @expand-all="expandAll"
      @collapse-all="handleCollapseAll"
      @cleanup-ghosts="handleCleanupGhosts"
    />

    <!-- Tree Body -->
    <div class="divide-y divide-gray-100">
      <CookieGroupBlock
        v-for="group in cookieGroups"
        :key="group.id"
        :group="group"
        :collapsed="isGroupCollapsed(group.id)"
        @toggle="toggleCookieGroup(group.id)"
        @delete-group="handleDeleteCookieGroup(group)"
      >
        <AccountRow
          v-for="acc in group.accounts"
          :key="acc.id"
          :account="acc"
          :active="acc.id === activeId"
          :activating="accountsStore.activatingId === acc.id"
          :force-expanded="forceExpandAllModels"
          @activate="accountsStore.activateAccount(acc.id)"
          @delete="handleDeleteAccount(acc)"
          @edit-name="emit('editName', acc)"
          @clear-cooldown="acc.session_expired ? handleReverifyAccount(acc) : handleClearAccountCooldown(acc.id)"
          @clear-model="handleClearModelCooldown(acc.id, $event)"
        />
      </CookieGroupBlock>

      <!-- Empty State -->
      <div
        v-if="!filteredAccounts.length"
        class="py-16 text-center text-gray-400 space-y-3"
      >
        <Cookie class="w-10 h-10 text-gray-300 mx-auto" />
        <div class="text-sm font-medium text-gray-600">
          {{ searchKeyword || statusFilter !== 'all' ? '未找到匹配的账号' : '未导入账号' }}
        </div>
        <p class="text-xs text-gray-400 max-w-sm mx-auto">
          {{ searchKeyword || statusFilter !== 'all' ? '请尝试更换搜索词或筛选条件。' : '点击上方导入按钮添加凭据。' }}
        </p>
      </div>
    </div>
  </div>
</template>
