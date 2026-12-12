<script setup lang="ts">
import { ref, computed, watch } from 'vue'
import type {
  TierQuotasConfig,
  TierQuotaTierConfig,
  TierQuotaRule,
  TierQuotaOverrideValue,
  TierQuotaOverrideObject,
  MatchRules,
} from './types.ts'
import TierOverviewMatrix from './TierOverviewMatrix.vue'
import TierRuleCard from './TierRuleCard.vue'
import TierOverridesSection from './TierOverridesSection.vue'
import FieldHelpTip from './FieldHelpTip.vue'
import Button from '@/components/ui/Button.vue'
import { useConfirm } from '@/composables/useConfirm.ts'
import { formatTokenCount } from '@/utils/format.ts'
import { Gauge, Plus, Trash2, Copy, Layers, Sparkles } from 'lucide-vue-next'

const props = defineProps<{
  tierQuotas: TierQuotasConfig
  filterKeyword?: string
}>()

const emit = defineEmits<{
  'update:tierQuotas': [val: TierQuotasConfig]
}>()

const { confirm } = useConfirm()
const STANDARD_TIERS = ['Free', 'Plus', 'Pro', 'Ultra', 'Ultra_20X']

const tierNames = computed(() => {
  const keys = Object.keys(props.tierQuotas || {}).filter((k) => k !== 'overrides')
  return keys.length ? keys : ['Free', 'Plus', 'Pro', 'Ultra', 'Ultra_20X']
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
  const raw = props.tierQuotas?.[selectedTier.value]
  if (raw && typeof raw === 'object') {
    return raw as TierQuotaTierConfig
  }
  return { default_limit: 20 }
})

interface RuleEntry {
  key: string
  rule: TierQuotaRule
}

const currentTierRules = computed<RuleEntry[]>(() => {
  const td = currentTierData.value
  const kw = (props.filterKeyword || '').trim().toLowerCase()
  const list: RuleEntry[] = []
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
  const raw = props.tierQuotas?.overrides
  const map = raw && typeof raw === 'object' ? raw : {}
  const kw = (props.filterKeyword || '').trim().toLowerCase()
  return Object.entries(map).filter(([m]) => !kw || m.toLowerCase().includes(kw))
})

function patchTier(tierName: string, updater: (tierObj: TierQuotaTierConfig) => TierQuotaTierConfig) {
  const currentTier = props.tierQuotas?.[tierName]
  const tierCopy: TierQuotaTierConfig =
    currentTier && typeof currentTier === 'object' ? { ...(currentTier as TierQuotaTierConfig) } : {}
  emit('update:tierQuotas', {
    ...(props.tierQuotas || {}),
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
  if (!props.tierQuotas?.[name]) {
    emit('update:tierQuotas', {
      ...(props.tierQuotas || {}),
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
  const next = { ...(props.tierQuotas || {}) }
  delete next[tierName]
  emit('update:tierQuotas', next)
}

function handleCopyTierTo() {
  const target = copyTargetTier.value.trim()
  if (!target || target === selectedTier.value || target === 'overrides') return
  const cloned = structuredClone(currentTierData.value)
  emit('update:tierQuotas', {
    ...(props.tierQuotas || {}),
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
  if (!newKey || newKey === oldKey || newKey === 'default_limit' || newKey === 'default_token_limit') return
  patchTier(selectedTier.value, (tierObj) => {
    if (tierObj[newKey]) return tierObj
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
      (k) => k !== 'default_limit' && k !== 'default_token_limit' && typeof tierObj[k] === 'object',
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
  const raw = props.tierQuotas?.overrides
  const ovCopy: Record<string, TierQuotaOverrideValue> =
    raw && typeof raw === 'object' ? { ...raw } : {}
  emit('update:tierQuotas', {
    ...(props.tierQuotas || {}),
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
</script>

<template>
  <div class="space-y-6">
    <TierOverviewMatrix
      :tier-quotas="tierQuotas"
      :tier-names="tierNames"
      :selected-tier="selectedTier"
      @select-tier="selectedTier = $event"
    />

    <!-- Tier Selector Bar + Add/Copy Controls -->
    <div class="flex flex-col lg:flex-row lg:items-center justify-between gap-3 border-b border-gray-100 pb-4">
      <div class="flex items-center gap-1.5 flex-wrap">
        <button
          v-for="tName in tierNames"
          :key="tName"
          type="button"
          class="px-3 py-1.5 rounded-xl text-xs font-mono font-semibold transition-all cursor-pointer border"
          :class="[
            selectedTier === tName
              ? 'bg-brand-600 text-white border-brand-600 shadow-xs'
              : 'bg-gray-50 text-gray-700 border-gray-200 hover:bg-gray-100',
          ]"
          @click="selectedTier = tName"
        >
          {{ tName }}
        </button>
      </div>

      <div class="flex items-center gap-2 flex-wrap">
        <div class="flex items-center gap-1">
          <select
            v-model="copyTargetTier"
            class="px-2.5 py-1.5 bg-gray-50 border border-gray-200 rounded-xl text-xs font-mono outline-none focus:border-brand-500"
          >
            <option value="">
              复制当前配置到...
            </option>
            <option
              v-for="tOpt in [...new Set([...STANDARD_TIERS, ...tierNames])].filter((t) => t !== selectedTier)"
              :key="tOpt"
              :value="tOpt"
            >
              {{ tOpt }}
            </option>
          </select>
          <Button
            v-if="copyTargetTier"
            variant="secondary"
            size="sm"
            @click="handleCopyTierTo"
          >
            <Copy class="w-3.5 h-3.5" />
            <span>覆盖复制</span>
          </Button>
        </div>

        <div class="flex items-center gap-1">
          <input
            v-model="newTierName"
            type="text"
            placeholder="新增层级名..."
            class="w-28 px-2.5 py-1.5 bg-gray-50 border border-gray-200 rounded-xl text-xs font-mono outline-none focus:bg-white focus:border-brand-500"
            @keydown.enter.prevent="handleAddTier"
          >
          <Button
            variant="secondary"
            size="sm"
            :disabled="!newTierName.trim()"
            @click="handleAddTier"
          >
            <Plus class="w-3.5 h-3.5" />
            <span>新增层级</span>
          </Button>
        </div>

        <button
          v-if="!STANDARD_TIERS.includes(selectedTier) && tierNames.length > 1"
          type="button"
          class="p-1.5 text-gray-400 hover:text-rose-600 hover:bg-rose-50 rounded-lg transition-colors cursor-pointer"
          title="删除当前自定义层级"
          @click="handleDeleteTier(selectedTier)"
        >
          <Trash2 class="w-4 h-4" />
        </button>
      </div>
    </div>

    <!-- Selected Tier Defaults & Rules -->
    <div class="space-y-4">
      <div class="p-4 bg-gray-50/70 border border-gray-200/80 rounded-2xl grid grid-cols-1 md:grid-cols-2 gap-4">
        <div class="space-y-1.5">
          <div class="flex items-center justify-between">
            <label class="text-xs font-bold text-gray-800 flex items-center gap-1.5">
              <Gauge class="w-3.5 h-3.5 text-brand-600" />
              <span>{{ selectedTier }} 默认请求额度 (default_limit)</span>
            </label>
            <FieldHelpTip schema-key="quota.default_limit" />
          </div>
          <div class="flex items-center gap-2">
            <input
              type="number"
              min="1"
              :value="currentTierData.default_limit ?? 20"
              class="w-full px-3 py-2 bg-white border border-gray-200 rounded-xl text-xs font-mono outline-none focus:border-brand-500 focus:ring-2 focus:ring-brand-500/20"
              @input="updateTierDefaultLimit('default_limit', ($event.target as HTMLInputElement).value)"
            >
            <span class="text-xs text-gray-500 shrink-0">次/日</span>
          </div>
        </div>

        <div class="space-y-1.5">
          <div class="flex items-center justify-between">
            <label class="text-xs font-bold text-gray-800 flex items-center gap-1.5">
              <Sparkles class="w-3.5 h-3.5 text-brand-600" />
              <span>{{ selectedTier }} 默认 Token 上限 (可选)</span>
            </label>
            <FieldHelpTip schema-key="quota.daily_token_limit" />
          </div>
          <div class="flex items-center gap-2">
            <input
              type="number"
              min="1"
              :value="currentTierData.default_token_limit ?? ''"
              placeholder="留空表示不限制 Token"
              class="w-full px-3 py-2 bg-white border border-gray-200 rounded-xl text-xs font-mono outline-none focus:border-brand-500 focus:ring-2 focus:ring-brand-500/20"
              @input="updateTierDefaultLimit('default_token_limit', ($event.target as HTMLInputElement).value)"
            >
            <span class="text-xs text-gray-500 shrink-0 font-mono">
              {{ currentTierData.default_token_limit ? formatTokenCount(currentTierData.default_token_limit) : '不限' }}
            </span>
          </div>
        </div>
      </div>

      <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-3">
        <div>
          <h4 class="text-xs font-bold text-gray-900 flex items-center gap-2">
            <Layers class="w-4 h-4 text-brand-600" />
            <span>{{ selectedTier }} 模型分类额度规则（自上而下优先匹配）</span>
          </h4>
          <p class="text-[11px] text-gray-400 mt-0.5">
            提示：更具体的规则（如 image_models / hydrogen_models）应排在泛匹配（如 flash_models / pro_models）之前
          </p>
        </div>

        <div class="flex items-center gap-2">
          <input
            v-model="newRuleName"
            type="text"
            placeholder="规则键名，如 hydrogen_models"
            class="px-3 py-1.5 bg-gray-50 border border-gray-200 rounded-xl text-xs font-mono outline-none focus:bg-white focus:border-brand-500"
            @keydown.enter.prevent="handleAddRule"
          >
          <Button
            variant="secondary"
            size="sm"
            @click="handleAddRule"
          >
            <Plus class="w-3.5 h-3.5" />
            <span>添加规则</span>
          </Button>
        </div>
      </div>

      <div
        v-if="currentTierRules.length"
        class="space-y-3"
      >
        <TierRuleCard
          v-for="(entry, idx) in currentTierRules"
          :key="entry.key"
          :rule-key="entry.key"
          :rule="entry.rule"
          :index="idx"
          :is-last="idx === currentTierRules.length - 1"
          @rename="handleRenameRule(entry.key, $event)"
          @move="handleMoveRule(entry.key, $event)"
          @delete="handleDeleteRule(entry.key)"
          @update:daily-limit="updateRuleDailyLimit(entry.key, $event)"
          @update:token-limit="updateRuleTokenLimit(entry.key, $event)"
          @update:match="(field, tags) => updateRuleMatch(entry.key, field, tags)"
        />
      </div>

      <div
        v-else
        class="p-6 text-center text-gray-400 text-xs border border-dashed border-gray-200 rounded-2xl"
      >
        当前层级暂无模型分类规则，全部模型将使用默认额度。
      </div>
    </div>

    <TierOverridesSection
      :overrides="filteredOverrides"
      @add="handleAddOverride"
      @update="updateOverrideField"
      @delete="handleDeleteOverride"
    />
  </div>
</template>
