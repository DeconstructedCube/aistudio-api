<script setup lang="ts">
import { ref, computed, watch } from 'vue'
import type { AccountWithStats } from '@/types/accounts.ts'
import Badge from '@/components/ui/Badge.vue'
import AccountIdentityCell from './AccountIdentityCell.vue'
import AccountStatusBadge from './AccountStatusBadge.vue'
import AccountRowActions from './AccountRowActions.vue'
import ModelQuotaGrid from './ModelQuotaGrid.vue'
import { useAccountsStore } from '@/stores/accounts.ts'

const props = defineProps<{
  account: AccountWithStats
  active: boolean
  activating?: boolean
  forceExpanded?: boolean
}>()

const emit = defineEmits<{
  activate: []
  delete: []
  editName: []
  clearCooldown: []
  clearModel: [model: string]
}>()

const modelsExpanded = ref(false)

watch(
  () => props.forceExpanded,
  (val) => {
    if (val !== undefined) {
      modelsExpanded.value = val
    }
  },
  { immediate: true },
)

const todayRequests = computed(() => {
  const reqs = props.account.model_requests || {}
  return Object.values(reqs).reduce((sum, count) => sum + (Number(count) || 0), 0)
})

const accountsStore = useAccountsStore()
const detectingEmail = ref(false)
const detectingTier = ref(false)
const rotatingCookies = ref(false)
const togglingEnabled = ref(false)

const isEnabled = computed(() => props.account.enabled !== false)

const activeCooldownModels = computed<Array<[string, number]>>(() => {
  const cds = props.account.model_cooldowns || {}
  return Object.entries(cds)
    .filter(([, sec]) => Number(sec) > 0)
    .map(([m, sec]) => [m, Number(sec)])
})

async function handleToggleEnabled() {
  togglingEnabled.value = true
  try {
    await accountsStore.toggleAccountEnabled(props.account.id)
  } finally {
    togglingEnabled.value = false
  }
}

async function handleSaveGroup(group: string) {
  await accountsStore.updateAccountGroup(props.account.id, group)
}

async function handleDetectEmail() {
  detectingEmail.value = true
  try {
    await accountsStore.detectAccountEmail(props.account.id)
  } finally {
    detectingEmail.value = false
  }
}

async function handleDetectTier() {
  detectingTier.value = true
  try {
    await accountsStore.detectAccountTier(props.account.id)
  } finally {
    detectingTier.value = false
  }
}

async function handleRotateCookies() {
  rotatingCookies.value = true
  try {
    await accountsStore.rotateAccountCookies(props.account.id)
  } finally {
    rotatingCookies.value = false
  }
}
</script>

<template>
  <div
    class="relative bg-white border rounded-xl p-3 shadow-2xs transition-all hover:shadow-xs"
    :class="[
      !isEnabled
        ? 'border-gray-200 bg-gray-50/60 opacity-60'
        : account.session_expired
          ? 'border-rose-300 bg-rose-50/20'
          : active
            ? 'border-brand-300 bg-brand-50/20 ring-1 ring-brand-400/20'
            : 'border-gray-200/80 hover:border-gray-300',
    ]"
  >
    <!-- Sub-Account Header Bar -->
    <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-2">
      <AccountIdentityCell
        :account="account"
        :active="active"
        :is-enabled="isEnabled"
        :toggling-enabled="togglingEnabled"
        :detecting-tier="detectingTier"
        @toggle-enabled="handleToggleEnabled"
        @detect-tier="handleDetectTier"
        @save-group="handleSaveGroup"
        @edit-name="emit('editName')"
      />

      <!-- Sub-Account Stats & Controls -->
      <div class="flex items-center gap-2 sm:gap-3 shrink-0 flex-wrap">
        <div class="flex items-center gap-2 text-xs font-mono">
          <span class="text-gray-700">今日: <strong>{{ todayRequests }}</strong></span>
          <span class="text-gray-400">· 累计: <strong>{{ account.requests || 0 }}</strong></span>
          <Badge
            variant="green"
            size="sm"
          >
            {{ account.success || 0 }}
          </Badge>
          <Badge
            :variant="(account.rate_limited || 0) > 0 ? 'red' : 'gray'"
            size="sm"
          >
            429: {{ account.rate_limited || 0 }}
          </Badge>
        </div>

        <AccountStatusBadge
          :account="account"
          :active="active"
          :is-enabled="isEnabled"
          :active-cooldown-models="activeCooldownModels"
        />

        <AccountRowActions
          :account="account"
          :active="active"
          :is-enabled="isEnabled"
          :activating="activating"
          :rotating-cookies="rotatingCookies"
          :detecting-email="detectingEmail"
          :has-active-cooldown="activeCooldownModels.length > 0"
          :models-expanded="modelsExpanded"
          @activate="emit('activate')"
          @delete="emit('delete')"
          @clear-cooldown="emit('clearCooldown')"
          @rotate-cookies="handleRotateCookies"
          @detect-email="handleDetectEmail"
          @toggle-models="modelsExpanded = !modelsExpanded"
        />
      </div>
    </div>

    <!-- Level 3: Per-Model Independent Quota/Rate Limits -->
    <ModelQuotaGrid
      v-if="modelsExpanded"
      :account="account"
      @clear-model="emit('clearModel', $event)"
    />
  </div>
</template>
