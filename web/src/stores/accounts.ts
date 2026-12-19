import { defineStore } from 'pinia'
import { ref, computed, type Ref } from 'vue'
import { accountsApi } from '@/api/accounts.ts'
import { useSystemStore } from './system.ts'
import type {
  Account,
  AccountWithStats,
  AccountRotationStats,
  ImportCookiesRequest,
  ProbeAndImportRequest,
  ImportBundleRequest,
  AccountPreset,
} from '@/types'
import { useToastStore } from './toast.ts'

export const useAccountsStore = defineStore('accounts', () => {
  const accounts = ref<Account[]>([])
  const activeAccount = ref<Account | null>(null)
  const systemStore = useSystemStore()
  const rotationAccounts = computed<Record<string, AccountRotationStats>>(() => {
    return systemStore.rotation?.accounts || {}
  })
  const loading = ref(false)
  const activatingId = ref<string | null>(null)
  const importing = ref(false)
  const refreshingTiers = ref(false)
  const presets = ref<AccountPreset[]>([])
  const groups = ref<string[]>([])
  const applyingPresetId = ref<string | null>(null)
  const activeId = computed(() => activeAccount.value?.id || '')

  const accountRows = computed<AccountWithStats[]>(() => {
    return accounts.value.map((a) => {
      const rot = rotationAccounts.value[a.id] || {}
      return {
        ...a,
        ...rot,
      }
    })
  })

  let fetchAllPromise: Promise<void> | null = null

  async function fetchAll() {
    if (fetchAllPromise) return fetchAllPromise
    loading.value = true
    fetchAllPromise = (async () => {
      try {
        const [accsRes, activeRes] = await Promise.allSettled([
          accountsApi.list(),
          accountsApi.getActive(),
          systemStore.fetchRotation(),
        ])

        if (accsRes.status === 'fulfilled') {
          accounts.value = accsRes.value
        } else {
          const reasonMsg =
            accsRes.reason instanceof Error ? accsRes.reason.message : String(accsRes.reason)
          console.warn('获取账号列表失败，保留当前展示数据:', accsRes.reason)
          useToastStore().error(`获取账号列表失败: ${reasonMsg}`)
        }

        if (activeRes.status === 'fulfilled') {
          activeAccount.value = activeRes.value
        } else {
          console.warn('获取当前激活账号失败，保留当前状态:', activeRes.reason)
        }
      } finally {
        loading.value = false
        fetchAllPromise = null
      }
    })()
    return fetchAllPromise
  }

  async function runStoreAction<T>(
    action: () => Promise<T>,
    options: {
      fallbackError: string
      onSuccess?: (result: T) => void | Promise<void>
      refresh?: 'all' | 'allAndGroups' | 'presets' | 'none'
      refreshOnError?: boolean
      pendingRef?: Ref<boolean>
      onFinally?: () => void
    },
  ): Promise<{ ok: true; value: T } | { ok: false }> {
    const toast = useToastStore()
    if (options.pendingRef) options.pendingRef.value = true
    try {
      const value = await action()
      if (options.onSuccess) {
        await options.onSuccess(value)
      }
      if (options.refresh === 'all') {
        await fetchAll()
      } else if (options.refresh === 'allAndGroups') {
        await Promise.all([fetchAll(), fetchGroups()])
      } else if (options.refresh === 'presets') {
        await fetchPresets()
      }
      return { ok: true, value }
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : options.fallbackError
      toast.error(msg)
      if (options.refreshOnError) {
        await fetchAll()
      }
      return { ok: false }
    } finally {
      if (options.pendingRef) options.pendingRef.value = false
      options.onFinally?.()
    }
  }

  async function fetchPresets() {
    try {
      presets.value = await accountsApi.listPresets()
    } catch {
      // ignore
    }
  }

  async function fetchGroups() {
    try {
      groups.value = await accountsApi.listGroups()
    } catch {
      // ignore
    }
  }

  async function toggleAccountEnabled(id: string, enabled?: boolean) {
    const toast = useToastStore()
    const res = await runStoreAction(() => accountsApi.toggle(id, enabled), {
      fallbackError: '切换状态失败',
      onSuccess: (updated) => {
        toast.success(`账号已${updated.enabled ? '启用' : '停用'}`)
      },
      refresh: 'all',
    })
    return res.ok ? res.value : null
  }

  async function updateAccountGroup(id: string, group: string) {
    const toast = useToastStore()
    const res = await runStoreAction(() => accountsApi.updateGroup(id, group), {
      fallbackError: '更新分组失败',
      onSuccess: () => {
        toast.success('分组已更新')
      },
      refresh: 'allAndGroups',
    })
    return res.ok ? res.value : null
  }

  async function applyPreset(presetId: string) {
    const toast = useToastStore()
    applyingPresetId.value = presetId
    const res = await runStoreAction(() => accountsApi.applyPreset(presetId), {
      fallbackError: '应用方案失败',
      onSuccess: (applied) => {
        toast.success(`已应用「${applied.preset_name}」: 启用 ${applied.enabled_count} 个`)
      },
      refresh: 'all',
      onFinally: () => {
        applyingPresetId.value = null
      },
    })
    return res.ok
  }

  async function createSnapshotPreset(name: string, description = '') {
    const toast = useToastStore()
    const res = await runStoreAction(
      () => accountsApi.createSnapshotPreset({ name, description }),
      {
        fallbackError: '保存方案失败',
        onSuccess: (created) => {
          toast.success(`方案「${created.name}」已保存`)
        },
        refresh: 'presets',
      },
    )
    return res.ok ? res.value : null
  }

  async function deletePreset(presetId: string) {
    const toast = useToastStore()
    const res = await runStoreAction(() => accountsApi.deletePreset(presetId), {
      fallbackError: '删除方案失败',
      onSuccess: () => {
        toast.success('方案已删除')
      },
      refresh: 'presets',
    })
    return res.ok
  }

  async function activateAccount(id: string) {
    const toast = useToastStore()
    activatingId.value = id
    await runStoreAction(() => accountsApi.activate(id), {
      fallbackError: '激活失败',
      onSuccess: (updated) => {
        activeAccount.value = updated
        toast.success(`已成功激活账号: ${updated.name || updated.email || updated.id}`)
      },
      refresh: 'all',
      refreshOnError: true,
      onFinally: () => {
        activatingId.value = null
      },
    })
  }

  async function deleteAccount(id: string) {
    const toast = useToastStore()
    await runStoreAction(() => accountsApi.delete(id), {
      fallbackError: '删除失败',
      onSuccess: () => {
        toast.success('账号已删除')
      },
      refresh: 'allAndGroups',
    })
  }

  async function deleteCookieGroup(cookieId: string) {
    const toast = useToastStore()
    await runStoreAction(() => accountsApi.deleteCookieGroup(cookieId), {
      fallbackError: '删除失败',
      onSuccess: (res) => {
        toast.success(`已成功删除该 Cookie 凭据下的全部 ${res.deleted} 个子账号`)
      },
      refresh: 'allAndGroups',
    })
  }

  async function updateAccountName(id: string, name: string) {
    const toast = useToastStore()
    await runStoreAction(() => accountsApi.update(id, name), {
      fallbackError: '更新失败',
      onSuccess: () => {
        toast.success('账号名称已更新')
      },
      refresh: 'all',
    })
  }

  async function importCookies(payload: ImportCookiesRequest) {
    const toast = useToastStore()
    const res = await runStoreAction(() => accountsApi.importCookies(payload), {
      fallbackError: '导入失败',
      pendingRef: importing,
      onSuccess: (imported) => {
        toast.success(`导入成功: 解析出 ${imported.cookie_count} 个 Cookie (u/${imported.auth_user})`)
      },
      refresh: 'all',
    })
    return res.ok
  }

  async function probeAndImport(payload: ProbeAndImportRequest) {
    const toast = useToastStore()
    const res = await runStoreAction(() => accountsApi.probeAndImport(payload), {
      fallbackError: '自动探活导入失败',
      pendingRef: importing,
      onSuccess: (imported) => {
        toast.success(`已完成探测并导入 ${imported.imported_count} 个账号`)
      },
      refresh: 'all',
    })
    return res.ok
  }

  async function importBundle(payload: ImportBundleRequest) {
    const toast = useToastStore()
    const res = await runStoreAction(() => accountsApi.importBundle(payload), {
      fallbackError: '批量导入失败',
      pendingRef: importing,
      onSuccess: (imported) => {
        toast.success(`批量导入成功: 已入库 ${imported.imported_count} 个账号`)
      },
      refresh: 'all',
    })
    return res.ok
  }

  async function detectAccountEmail(id: string) {
    const toast = useToastStore()
    const res = await runStoreAction(() => accountsApi.detectEmail(id), {
      fallbackError: '识别邮箱失败',
      onSuccess: (detected) => {
        const tierSuffix = detected.tier ? ` · 等级: ${detected.tier}` : ''
        if (detected.email) {
          toast.success(`已成功识别账号邮箱: ${detected.email}${tierSuffix}`)
        } else {
          toast.info(`未在当前页面识别到有效邮箱${tierSuffix}`)
        }
      },
      refresh: 'all',
    })
    return res.ok ? res.value : null
  }

  async function detectAccountTier(id: string) {
    const toast = useToastStore()
    const res = await runStoreAction(() => accountsApi.detectTier(id), {
      fallbackError: '探测订阅等级失败',
      onSuccess: (detected) => {
        toast.success(`已更新账号订阅等级: ${detected.tier || 'Free'}`)
      },
      refresh: 'all',
    })
    return res.ok ? res.value : null
  }

  async function refreshAllTiers() {
    const toast = useToastStore()
    const res = await runStoreAction(() => accountsApi.refreshAllTiers(), {
      fallbackError: '批量检测订阅等级失败',
      pendingRef: refreshingTiers,
      onSuccess: (refreshed) => {
        toast.success(`已校对 ${refreshed.checked} 个账号订阅等级（变更 ${refreshed.updated} 个）`)
      },
      refresh: 'all',
    })
    return res.ok ? res.value : null
  }

  async function updateAccountTier(id: string, tier: string) {
    const toast = useToastStore()
    const res = await runStoreAction(() => accountsApi.updateTier(id, tier), {
      fallbackError: '更新订阅等级失败',
      onSuccess: (updated) => {
        toast.success(`订阅等级已手动设为: ${updated.tier || tier}`)
      },
      refresh: 'all',
    })
    return res.ok ? res.value : null
  }

  async function rotateAccountCookies(id: string) {
    const toast = useToastStore()
    const res = await runStoreAction(() => accountsApi.rotateCookies(id), {
      fallbackError: 'Cookie 续期失败',
      onSuccess: (rotated) => {
        if (rotated.ok) {
          const updatedCount = rotated.updated?.length || 0
          toast.success(
            updatedCount > 0
              ? `Cookie 续期完成，已更新 ${updatedCount} 项`
              : 'Cookie 探活正常，无需轮换',
          )
        } else {
          toast.error(rotated.error || `Cookie 续期失败 (status=${rotated.status})`)
        }
      },
      refresh: 'all',
    })
    return res.ok ? res.value : null
  }

  return {
    accounts,
    activeAccount,
    activeId,
    rotationAccounts,
    accountRows,
    loading,
    activatingId,
    importing,
    refreshingTiers,
    fetchAll,
    activateAccount,
    deleteAccount,
    deleteCookieGroup,
    updateAccountName,
    importCookies,
    probeAndImport,
    importBundle,
    detectAccountEmail,
    detectAccountTier,
    refreshAllTiers,
    updateAccountTier,
    rotateAccountCookies,
    presets,
    groups,
    applyingPresetId,
    fetchPresets,
    fetchGroups,
    toggleAccountEnabled,
    updateAccountGroup,
    applyPreset,
    createSnapshotPreset,
    deletePreset,
  }
})
