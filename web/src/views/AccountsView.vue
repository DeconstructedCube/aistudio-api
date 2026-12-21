<script setup lang="ts">
import { ref, computed, onMounted } from 'vue'
import { useAccountsStore } from '@/stores/accounts.ts'
import { useSystemStore } from '@/stores/system.ts'
import { useConfirm } from '@/composables/useConfirm.ts'
import { usePolling } from '@/composables/usePolling.ts'
import type { AccountWithStats } from '@/types/accounts.ts'
import Button from '@/components/ui/Button.vue'
import AccountTable from '@/components/accounts/AccountTable.vue'
import AccountPresetsRibbon from '@/components/accounts/AccountPresetsRibbon.vue'
import AccountGroupTabs from '@/components/accounts/AccountGroupTabs.vue'
import SavePresetSnapshotModal from '@/components/accounts/SavePresetSnapshotModal.vue'
import CookieImportModal from '@/components/modals/CookieImportModal.vue'
import EditAccountModal from '@/components/modals/EditAccountModal.vue'
import { Plus, RotateCcw, ArrowRightLeft } from 'lucide-vue-next'

const accountsStore = useAccountsStore()
const systemStore = useSystemStore()
const { confirm } = useConfirm()

const importModalOpen = ref(false)
const editModalOpen = ref(false)
const editingAccount = ref<AccountWithStats | null>(null)
const snapshotModalOpen = ref(false)
const selectedGroup = ref<string>('ALL')

onMounted(() => {
  void accountsStore.fetchPresets()
  void accountsStore.fetchGroups()
})

usePolling(() => accountsStore.fetchAll(), 8000)

const allGroups = computed(() => {
  const set = new Set<string>()
  accountsStore.accounts.forEach((a) => {
    if (a.group) set.add(a.group)
  })
  accountsStore.groups.forEach((g) => {
    if (g) set.add(g)
  })
  return Array.from(set).sort()
})

const filteredAccounts = computed(() => {
  if (selectedGroup.value === 'ALL') {
    return accountsStore.accountRows
  }
  return accountsStore.accountRows.filter((a) => (a.group || 'default') === selectedGroup.value)
})

const enabledCount = computed(() => accountsStore.accounts.filter((a) => a.enabled !== false).length)

function handleEditName(acc: AccountWithStats) {
  editingAccount.value = acc
  editModalOpen.value = true
}

async function handleClearAllCooldowns() {
  if (await confirm({
    title: '重置所有冷却锁定',
    message: '确定要清除全部账号的所有模型 429 锁定吗？',
    confirmText: '重置锁定',
    variant: 'danger',
  })) {
    await systemStore.clearCooldown()
    await accountsStore.fetchAll()
  }
}

async function handleForceNext() {
  await systemStore.forceNextAccount()
  await accountsStore.fetchAll()
}

async function handleApplyPreset(presetId: string) {
  await accountsStore.applyPreset(presetId)
}

async function handleDeletePreset(presetId: string, name: string) {
  if (await confirm({
    title: '删除预设方案',
    message: `确定删除自定义方案「${name}」吗？`,
    confirmText: '删除',
    variant: 'danger',
  })) {
    await accountsStore.deletePreset(presetId)
  }
}
</script>

<template>
  <div class="space-y-5">
    <!-- Top Action Bar -->
    <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-4">
      <div class="flex items-center gap-3">
        <h2 class="text-xl font-bold text-gray-900 tracking-tight">
          账号管理
        </h2>
      </div>

      <div class="flex items-center gap-2 flex-wrap">
        <Button
          variant="outline"
          size="md"
          :loading="systemStore.resettingCooldown"
          title="清除所有账号的 429 冷却与配额耗尽标记"
          @click="handleClearAllCooldowns"
        >
          <RotateCcw class="w-4 h-4" />
          <span>重置锁定</span>
        </Button>

        <Button
          variant="outline"
          size="md"
          :loading="accountsStore.refreshingTiers"
          title="向 Google AI Studio 重新探测全部账号邮箱与订阅等级"
          @click="accountsStore.refreshAllTiers()"
        >
          <RotateCcw class="w-4 h-4" />
          <span>重检订阅等级</span>
        </Button>

        <Button
          variant="outline"
          size="md"
          :loading="systemStore.switchingNext"
          title="手动顺延切换至下一个可用账号"
          @click="handleForceNext"
        >
          <ArrowRightLeft class="w-4 h-4" />
          <span>切换下一账号</span>
        </Button>

        <Button
          variant="primary"
          size="md"
          @click="importModalOpen = true"
        >
          <Plus class="w-4 h-4" />
          <span>导入 Cookies</span>
        </Button>
      </div>
    </div>

    <AccountPresetsRibbon
      :presets="accountsStore.presets"
      :applying-preset-id="accountsStore.applyingPresetId"
      @open-snapshot-modal="snapshotModalOpen = true"
      @apply-preset="handleApplyPreset"
      @delete-preset="handleDeletePreset"
    />

    <AccountGroupTabs
      v-model:selected-group="selectedGroup"
      :groups="allGroups"
      :total-count="accountsStore.accounts.length"
    />

    <AccountTable
      :accounts="filteredAccounts"
      :active-id="accountsStore.activeId"
      @edit-name="handleEditName"
    />

    <SavePresetSnapshotModal
      v-model="snapshotModalOpen"
      :enabled-count="enabledCount"
    />

    <CookieImportModal v-model="importModalOpen" />

    <EditAccountModal
      v-model="editModalOpen"
      :account="editingAccount"
    />
  </div>
</template>
