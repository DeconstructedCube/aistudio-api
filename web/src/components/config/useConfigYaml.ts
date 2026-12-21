import { ref, watch, computed, onMounted, onUnmounted } from 'vue'
import { onBeforeRouteLeave } from 'vue-router'
import YAML from 'yaml'
import type {
  ParsedConfigYaml,
  ModelDefaultsConfig,
  TierQuotasConfig,
  PaidModelRulesConfig,
  RotatorConfig,
} from './types.ts'
import { STANDARD_TIERS } from './constants.ts'
import { systemApi } from '@/api/system.ts'
import { useConfirm } from '@/composables/useConfirm.ts'
import { useToastStore } from '@/stores/toast.ts'

export type EditorTab = 'quotas' | 'paid' | 'rotator' | 'models' | 'yaml'

const SECTION_LABEL_MAP: Record<EditorTab, string> = {
  quotas: '订阅每日额度 (tier_quotas)',
  paid: '付费准入规则 (paid_model_rules)',
  rotator: '调度策略 (rotator)',
  models: '模型默认规则 (model_defaults)',
  yaml: '全部核心配置（保留 API Keys 与 WAA 节点）',
}

export function useConfigYaml(
  getInitialYaml: () => string | undefined,
  onSaved: () => void,
) {
  const toast = useToastStore()
  const { confirm } = useConfirm()

  const activeTab = ref<EditorTab>('quotas')
  const rawYaml = ref(getInitialYaml() || '')
  const parsedConfig = ref<ParsedConfigYaml>({})
  const yamlParseError = ref<string | null>(null)
  const saving = ref(false)
  const resetting = ref(false)
  const dictModalOpen = ref(false)

  const tabFilterKeywords = ref<{ quotas: string; models: string }>({
    quotas: '',
    models: '',
  })
  const filterKeyword = computed({
    get: () => tabFilterKeywords.value[activeTab.value === 'quotas' ? 'quotas' : 'models'],
    set: (val: string) => {
      tabFilterKeywords.value[activeTab.value === 'quotas' ? 'quotas' : 'models'] = val
    },
  })

  function parseYamlToState(content: string): boolean {
    try {
      const doc = YAML.parse(content) || {}
      if (typeof doc !== 'object' || doc === null) {
        throw new Error('YAML 顶层必须是字典结构')
      }
      parsedConfig.value = doc as ParsedConfigYaml
      yamlParseError.value = null
      return true
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : 'YAML 解析失败'
      yamlParseError.value = msg
      return false
    }
  }

  function syncStateToYaml(): string {
    try {
      const dumped = YAML.stringify(parsedConfig.value, {
        indent: 2,
      })
      rawYaml.value = dumped
      return dumped
    } catch (err) {
      console.error('序列化 YAML 失败:', err)
      return rawYaml.value
    }
  }

  const normalizedInitialYaml = ref('')
  const rawInitialYaml = ref('')
  const isDirty = ref(false)
  let dirtyCheckTimer: ReturnType<typeof setTimeout> | null = null

  function updateBaseline(val: string) {
    rawInitialYaml.value = val.trim()
    try {
      const doc = YAML.parse(val) || {}
      normalizedInitialYaml.value = YAML.stringify(doc, { indent: 2 }).trim()
    } catch {
      normalizedInitialYaml.value = val.trim()
    }
    isDirty.value = false
  }

  function scheduleDirtyCheck() {
    if (!rawInitialYaml.value) {
      isDirty.value = false
      return
    }
    if (activeTab.value === 'yaml') {
      const trimmed = rawYaml.value.trim()
      isDirty.value =
        trimmed !== rawInitialYaml.value && trimmed !== normalizedInitialYaml.value
    } else {
      isDirty.value = true
    }
    if (dirtyCheckTimer) clearTimeout(dirtyCheckTimer)
    dirtyCheckTimer = setTimeout(() => {
      if (!rawInitialYaml.value) {
        isDirty.value = false
        return
      }
      if (activeTab.value === 'yaml') {
        try {
          const doc = YAML.parse(rawYaml.value) || {}
          isDirty.value = YAML.stringify(doc, { indent: 2 }).trim() !== normalizedInitialYaml.value
        } catch {
          isDirty.value = rawYaml.value.trim() !== rawInitialYaml.value
        }
      } else {
        try {
          isDirty.value =
            YAML.stringify(parsedConfig.value, { indent: 2 }).trim() !== normalizedInitialYaml.value
        } catch {
          isDirty.value = false
        }
      }
    }, 250)
  }

  watch(
    getInitialYaml,
    (val) => {
      if (val !== undefined) {
        rawYaml.value = val
        parseYamlToState(val)
        updateBaseline(val)
      }
    },
    { immediate: true },
  )

  watch(rawYaml, () => {
    if (activeTab.value === 'yaml') {
      scheduleDirtyCheck()
    }
  })

  watch(parsedConfig, () => {
    if (activeTab.value !== 'yaml') {
      scheduleDirtyCheck()
    }
  })

  function switchTab(tab: EditorTab) {
    if (tab === 'yaml') {
      syncStateToYaml()
    } else if (activeTab.value === 'yaml') {
      const ok = parseYamlToState(rawYaml.value)
      if (!ok) {
        toast.error('当前 YAML 语法有误，无法切换至可视化视图: ' + yamlParseError.value)
        return
      }
    }
    activeTab.value = tab
  }

  function updateModelDefaults(val: ModelDefaultsConfig) {
    parsedConfig.value = {
      ...parsedConfig.value,
      model_defaults: val,
    }
  }

  function updateTierQuotas(val: TierQuotasConfig) {
    parsedConfig.value = {
      ...parsedConfig.value,
      tier_quotas: val,
    }
  }

  function updatePaidModelRules(val: PaidModelRulesConfig) {
    parsedConfig.value = {
      ...parsedConfig.value,
      paid_model_rules: val,
    }
  }

  function updateRotator(val: RotatorConfig) {
    parsedConfig.value = {
      ...parsedConfig.value,
      rotator: val,
    }
  }

  const availableQuotaTiers = computed(() => {
    const keys = Object.keys(parsedConfig.value.tier_quotas || {}).filter((k) => k !== 'overrides')
    return keys.length ? keys : [...STANDARD_TIERS]
  })

  async function handleResetDefaults() {
    if (
      !(await confirm({
        title: '恢复默认配置',
        message: `确定要将「${SECTION_LABEL_MAP[activeTab.value]}」恢复为系统默认推荐配置吗？`,
        confirmText: '恢复默认',
        variant: 'danger',
      }))
    ) {
      return
    }

    resetting.value = true
    try {
      const defaults = await systemApi.getConfigDefaults()
      const nextDoc: ParsedConfigYaml = { ...parsedConfig.value }
      if (activeTab.value === 'quotas' && defaults.tier_quotas) {
        nextDoc.tier_quotas = defaults.tier_quotas
      } else if (activeTab.value === 'paid' && defaults.paid_model_rules) {
        nextDoc.paid_model_rules = defaults.paid_model_rules
      } else if (activeTab.value === 'rotator' && defaults.rotator) {
        nextDoc.rotator = defaults.rotator
      } else if (activeTab.value === 'models' && defaults.model_defaults) {
        nextDoc.model_defaults = defaults.model_defaults
      } else {
        if (defaults.tier_quotas) nextDoc.tier_quotas = defaults.tier_quotas
        if (defaults.paid_model_rules) nextDoc.paid_model_rules = defaults.paid_model_rules
        if (defaults.rotator) nextDoc.rotator = defaults.rotator
        if (defaults.model_defaults) nextDoc.model_defaults = defaults.model_defaults
      }
      parsedConfig.value = nextDoc
      syncStateToYaml()
      toast.info(`已载入「${SECTION_LABEL_MAP[activeTab.value]}」默认配置，请点击右上角「保存并热重载」使其生效`)
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : '获取系统默认配置失败'
      toast.error(msg)
    } finally {
      resetting.value = false
    }
  }

  async function handleSave() {
    saving.value = true
    let contentToSave = rawYaml.value
    if (activeTab.value !== 'yaml') {
      contentToSave = syncStateToYaml()
    } else {
      const ok = parseYamlToState(rawYaml.value)
      if (!ok) {
        toast.error('YAML 格式错误: ' + yamlParseError.value)
        saving.value = false
        return
      }
    }

    try {
      await systemApi.updateConfigYaml(contentToSave)
      toast.success('配置已成功保存并完成热重载！')
      onSaved()
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : '保存配置失败'
      toast.error(msg)
    } finally {
      saving.value = false
    }
  }

  const hasUnsavedChanges = computed(() => isDirty.value)

  function handleBeforeUnload(e: BeforeUnloadEvent) {
    if (hasUnsavedChanges.value) {
      e.preventDefault()
      e.returnValue = ''
    }
  }

  onMounted(() => {
    window.addEventListener('beforeunload', handleBeforeUnload)
  })

  onUnmounted(() => {
    window.removeEventListener('beforeunload', handleBeforeUnload)
    if (dirtyCheckTimer) {
      clearTimeout(dirtyCheckTimer)
      dirtyCheckTimer = null
    }
  })

  onBeforeRouteLeave(async (_to, _from, next) => {
    if (hasUnsavedChanges.value) {
      const ok = await confirm({
        title: '放弃未保存的修改',
        message: '当前配置有未保存的修改，离开本页将丢失修改，确定离开吗？',
        confirmText: '离开',
        variant: 'danger',
      })
      next(ok ? undefined : false)
    } else {
      next()
    }
  })

  return {
    activeTab,
    rawYaml,
    parsedConfig,
    yamlParseError,
    saving,
    resetting,
    dictModalOpen,
    filterKeyword,
    availableQuotaTiers,
    hasUnsavedChanges,
    switchTab,
    updateModelDefaults,
    updateTierQuotas,
    updatePaidModelRules,
    updateRotator,
    handleResetDefaults,
    handleSave,
  }
}
