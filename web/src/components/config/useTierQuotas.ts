import { ref, computed, watch } from 'vue'
import type {
  TierQuotasConfig,
  TierQuotaTierConfig,
  TierQuotaRule,
  TierQuotaOverrideValue,
  TierQuotaOverrideObject,
  MatchRules,
} from './types.ts'
import { STANDARD_TIERS } from './constants.ts'
import { useConfirm } from '@/composables/useConfirm.ts'
import { useToastStore } from '@/stores/toast.ts'
import { deepClone } from '@/utils/clone.ts'

export interface TierRuleEntry {
  key: string
  rule: TierQuotaRule
}

export function useTierQuotas(
  getTierQuotas: () => TierQuotasConfig,
  getFilterKeyword: () => string | undefined,
  onUpdate: (val: TierQuotasConfig) => void,
) {
  const { confirm } = useConfirm()
  const toast = useToastStore()

  const tierNames = computed(() => {
    const keys = Object.keys(getTierQuotas() || {}).filter((k) => k !== 'overrides')
    return keys.length ? keys : [...STANDARD_TIERS]
  })

  const selectedTier = ref<string>(tierNames.value[0] || 'Free')
  const newTierName = ref('')
  const newRuleName = ref('')
  const copyTargetTier = ref('')

  watch(
    tierNames,
    (list) => {
      if (!list.includes(selectedTier.value)) {
        selectedTier.value = list[0] || 'Free'
      }
    },
    { immediate: true },
  )

  const currentTierData = computed<TierQuotaTierConfig>(() => {
    const raw = getTierQuotas()?.[selectedTier.value]
    if (raw && typeof raw === 'object') {
      return raw as TierQuotaTierConfig
    }
    return { default_limit: 20 }
  })

  const currentTierRules = computed<TierRuleEntry[]>(() => {
    const td = currentTierData.value
    const kw = (getFilterKeyword() || '').trim().toLowerCase()
    const list: TierRuleEntry[] = []
    for (const [k, v] of Object.entries(td)) {
      if (k === 'default_limit' || k === 'default_token_limit') continue
      if (v && typeof v === 'object') {
        const rule = v as TierQuotaRule
        if (kw) {
          const inKey = k.toLowerCase().includes(kw)
          const inContains = rule.match?.contains?.some((c) => c.toLowerCase().includes(kw))
          const inPrefix = rule.match?.prefixes?.some((p) => p.toLowerCase().includes(kw))
          const inExact = rule.match?.exact?.some((e) => e.toLowerCase().includes(kw))
          if (!inKey && !inContains && !inPrefix && !inExact) continue
        }
        list.push({ key: k, rule })
      }
    }
    return list
  })

  const filteredOverrides = computed<[string, TierQuotaOverrideValue][]>(() => {
    const raw = getTierQuotas()?.overrides
    const map = raw && typeof raw === 'object' ? raw : {}
    const kw = (getFilterKeyword() || '').trim().toLowerCase()
    return Object.entries(map).filter(([m]) => !kw || m.toLowerCase().includes(kw))
  })

  function patchTier(tierName: string, updater: (tierObj: TierQuotaTierConfig) => TierQuotaTierConfig) {
    const currentTier = getTierQuotas()?.[tierName]
    const tierCopy: TierQuotaTierConfig =
      currentTier && typeof currentTier === 'object' ? { ...(currentTier as TierQuotaTierConfig) } : {}
    onUpdate({
      ...(getTierQuotas() || {}),
      [tierName]: updater(tierCopy),
    })
  }

  function patchRule(ruleKey: string, updater: (rule: TierQuotaRule) => TierQuotaRule) {
    patchTier(selectedTier.value, (tierObj) => {
      const rawRule = tierObj[ruleKey]
      const baseRule: TierQuotaRule =
        rawRule && typeof rawRule === 'object' ? { ...(rawRule as TierQuotaRule) } : { daily_limit: 50 }
      return {
        ...tierObj,
        [ruleKey]: updater(baseRule),
      }
    })
  }

  function updateTierDefaultLimit(field: 'default_limit' | 'default_token_limit', rawVal: string) {
    patchTier(selectedTier.value, (tierObj) => {
      if (rawVal.trim() === '') {
        if (field === 'default_limit') {
          tierObj.default_limit = 20
        } else {
          delete tierObj.default_token_limit
        }
      } else {
        const parsed = Math.max(1, Math.floor(Number(rawVal)))
        if (!Number.isNaN(parsed)) {
          tierObj[field] = parsed
        }
      }
      return tierObj
    })
  }

  function handleAddTier() {
    const name = newTierName.value.trim()
    if (!name || name === 'overrides') return
    if (!getTierQuotas()?.[name]) {
      onUpdate({
        ...(getTierQuotas() || {}),
        [name]: { default_limit: 50 },
      })
    }
    selectedTier.value = name
    newTierName.value = ''
  }

  async function handleDeleteTier(tierName: string) {
    if (tierNames.value.length <= 1) return
    if (
      !(await confirm({
        title: '删除订阅层级',
        message: `确定要删除订阅层级 "${tierName}" 的额度配置吗？`,
        confirmText: '删除',
        variant: 'danger',
      }))
    ) {
      return
    }
    const next = { ...(getTierQuotas() || {}) }
    delete next[tierName]
    onUpdate(next)
  }

  async function handleCopyTierTo() {
    const target = copyTargetTier.value.trim()
    if (!target || target === selectedTier.value || target === 'overrides') return
    if (getTierQuotas()?.[target] !== undefined) {
      if (
        !(await confirm({
          title: '覆盖目标层级配置',
          message: `目标层级 "${target}" 已存在配置，确定要用 "${selectedTier.value}" 的配置覆盖它吗？`,
          confirmText: '覆盖',
          variant: 'danger',
        }))
      ) {
        return
      }
    }
    const cloned = deepClone(currentTierData.value)
    onUpdate({
      ...(getTierQuotas() || {}),
      [target]: cloned,
    })
    selectedTier.value = target
    copyTargetTier.value = ''
  }

  function handleAddRule() {
    const rawName = newRuleName.value.trim().replace(/\s+/g, '_')
    const ruleKey = rawName || `custom_rule_${currentTierRules.value.length + 1}`
    if (ruleKey === 'default_limit' || ruleKey === 'default_token_limit') return
    patchTier(selectedTier.value, (tierObj) => {
      if (!tierObj[ruleKey]) {
        tierObj[ruleKey] = {
          match: { contains: [] },
          daily_limit: Number(tierObj.default_limit ?? 50),
        }
      }
      return tierObj
    })
    newRuleName.value = ''
  }

  function handleRenameRule(oldKey: string, newKeyRaw: string) {
    const newKey = newKeyRaw.trim().replace(/\s+/g, '_')
    if (!newKey || newKey === oldKey) return
    if (newKey === 'default_limit' || newKey === 'default_token_limit') {
      toast.warning(`"${newKey}" 为保留字段名，无法使用`)
      return
    }
    if (currentTierData.value[newKey] !== undefined) {
      toast.warning(`规则 "${newKey}" 已存在，请使用其他名称`)
      return
    }
    patchTier(selectedTier.value, (tierObj) => {
      if (tierObj[newKey] !== undefined) return tierObj
      const rebuilt: TierQuotaTierConfig = {}
      for (const [k, v] of Object.entries(tierObj)) {
        rebuilt[k === oldKey ? newKey : k] = v
      }
      return rebuilt
    })
  }

  async function handleDeleteRule(ruleKey: string) {
    if (
      !(await confirm({
        title: '删除额度规则',
        message: `确定要删除规则 "${ruleKey}" 吗？`,
        confirmText: '删除',
        variant: 'danger',
      }))
    ) {
      return
    }
    patchTier(selectedTier.value, (tierObj) => {
      delete tierObj[ruleKey]
      return tierObj
    })
  }

  function handleMoveRule(ruleKey: string, direction: -1 | 1) {
    patchTier(selectedTier.value, (tierObj) => {
      const ruleKeys = Object.keys(tierObj).filter(
        (k) =>
          k !== 'default_limit' &&
          k !== 'default_token_limit' &&
          tierObj[k] !== null &&
          typeof tierObj[k] === 'object',
      )
      const idx = ruleKeys.indexOf(ruleKey)
      const targetIdx = idx + direction
      if (idx < 0 || targetIdx < 0 || targetIdx >= ruleKeys.length) return tierObj

      const temp = ruleKeys[idx]
      ruleKeys[idx] = ruleKeys[targetIdx]
      ruleKeys[targetIdx] = temp

      const rebuilt: TierQuotaTierConfig = {}
      for (const rk of ruleKeys) {
        rebuilt[rk] = tierObj[rk]
      }
      if (tierObj.default_limit !== undefined) rebuilt.default_limit = tierObj.default_limit
      if (tierObj.default_token_limit !== undefined) rebuilt.default_token_limit = tierObj.default_token_limit
      return rebuilt
    })
  }

  function updateRuleMatch(ruleKey: string, field: keyof MatchRules, tags: string[]) {
    patchRule(ruleKey, (rule) => {
      const nextMatch: MatchRules = { ...(rule.match || {}) }
      if (tags.length > 0) {
        nextMatch[field] = tags
      } else {
        delete nextMatch[field]
      }
      rule.match = nextMatch
      return rule
    })
  }

  function updateRuleDailyLimit(ruleKey: string, rawVal: string) {
    const parsed = Math.max(1, Math.floor(Number(rawVal)))
    if (Number.isNaN(parsed)) return
    patchRule(ruleKey, (rule) => ({ ...rule, daily_limit: parsed }))
  }

  function updateRuleTokenLimit(ruleKey: string, val: number | null | string) {
    patchRule(ruleKey, (rule) => {
      if (val === null || val === '') {
        delete rule.daily_token_limit
      } else {
        const parsed = Math.max(1, Math.floor(Number(val)))
        if (!Number.isNaN(parsed)) {
          rule.daily_token_limit = parsed
        }
      }
      return rule
    })
  }

  function patchOverrides(
    updater: (ov: Record<string, TierQuotaOverrideValue>) => Record<string, TierQuotaOverrideValue>,
  ) {
    const raw = getTierQuotas()?.overrides
    const ovCopy: Record<string, TierQuotaOverrideValue> =
      raw && typeof raw === 'object' ? { ...raw } : {}
    onUpdate({
      ...(getTierQuotas() || {}),
      overrides: updater(ovCopy),
    })
  }

  function handleAddOverride(modelId: string) {
    patchOverrides((ov) => {
      if (!(modelId in ov)) {
        ov[modelId] = { daily_limit: 50 }
      }
      return ov
    })
  }

  function updateOverrideField(
    modelId: string,
    field: 'daily_limit' | 'daily_token_limit',
    rawVal: string,
  ) {
    patchOverrides((ov) => {
      const raw = ov[modelId] ?? { daily_limit: 50 }
      const obj: TierQuotaOverrideObject =
        typeof raw === 'number' ? { daily_limit: raw } : { ...raw }
      if (rawVal === '') {
        if (field === 'daily_limit') {
          delete obj.daily_limit
        } else {
          delete obj.daily_token_limit
        }
      } else {
        const parsed = Math.max(1, Math.floor(Number(rawVal)))
        if (!Number.isNaN(parsed)) {
          obj[field] = parsed
        }
      }
      ov[modelId] =
        obj.daily_limit !== undefined && obj.daily_token_limit === undefined ? obj.daily_limit : obj
      return ov
    })
  }

  function handleDeleteOverride(modelId: string) {
    patchOverrides((ov) => {
      delete ov[modelId]
      return ov
    })
  }

  return {
    tierNames,
    selectedTier,
    newTierName,
    newRuleName,
    copyTargetTier,
    currentTierData,
    currentTierRules,
    filteredOverrides,
    updateTierDefaultLimit,
    handleAddTier,
    handleDeleteTier,
    handleCopyTierTo,
    handleAddRule,
    handleRenameRule,
    handleDeleteRule,
    handleMoveRule,
    updateRuleMatch,
    updateRuleDailyLimit,
    updateRuleTokenLimit,
    handleAddOverride,
    updateOverrideField,
    handleDeleteOverride,
  }
}
