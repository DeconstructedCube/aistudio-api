<script setup lang="ts">
import { useConfigYaml } from './useConfigYaml.ts'
import ConfigEditorHeader from './ConfigEditorHeader.vue'
import TierQuotasEditor from './TierQuotasEditor.vue'
import PaidModelRulesEditor from './PaidModelRulesEditor.vue'
import RotatorConfigEditor from './RotatorConfigEditor.vue'
import ModelDefaultsTab from './ModelDefaultsTab.vue'
import YamlSourceEditor from './YamlSourceEditor.vue'
import SchemaDictionaryModal from './SchemaDictionaryModal.vue'
import { AlertCircle, Search } from 'lucide-vue-next'

const props = defineProps<{
  initialYaml?: string
}>()

const emit = defineEmits<{
  saved: []
}>()

const {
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
} = useConfigYaml(
  () => props.initialYaml,
  () => emit('saved'),
)

defineExpose({
  hasUnsavedChanges,
})
</script>

<template>
  <div class="bg-white border border-gray-200/80 rounded-2xl p-6 shadow-xs space-y-5">
    <ConfigEditorHeader
      :active-tab="activeTab"
      :saving="saving"
      :resetting="resetting"
      @switch-tab="switchTab"
      @open-dict="dictModalOpen = true"
      @reset="handleResetDefaults"
      @save="handleSave"
    />

    <!-- Search Filter Bar in Quotas / Models Mode -->
    <div
      v-if="activeTab === 'models' || activeTab === 'quotas'"
      class="relative"
    >
      <Search class="w-4 h-4 text-gray-400 absolute left-3.5 top-1/2 -translate-y-1/2 pointer-events-none" />
      <input
        v-model="filterKeyword"
        type="text"
        :placeholder="activeTab === 'quotas' ? '筛选额度规则或模型覆盖（如：hydrogen、neon、flash）...' : '在下方快速筛选规则组或模型名称（如：image、gemini、gemma）...'"
        class="w-full pl-10 pr-4 py-2 bg-gray-50 border border-gray-200 rounded-xl text-xs outline-none focus:bg-white focus:border-brand-500 focus:ring-2 focus:ring-brand-500/20 font-mono transition-all"
      >
    </div>

    <!-- Error Banner if YAML is invalid -->
    <div
      v-if="yamlParseError"
      class="p-3.5 bg-rose-50 border border-rose-200 rounded-xl text-xs text-rose-800 flex items-start gap-2.5"
    >
      <AlertCircle class="w-4 h-4 text-rose-600 shrink-0 mt-0.5" />
      <div>
        <div class="font-semibold">
          YAML 语法解析错误
        </div>
        <div class="mt-0.5 font-mono text-[11px]">
          {{ yamlParseError }}
        </div>
      </div>
    </div>

    <!-- Mode 1: Tier Quotas Editor -->
    <TierQuotasEditor
      v-if="activeTab === 'quotas'"
      :tier-quotas="parsedConfig.tier_quotas || {}"
      :filter-keyword="filterKeyword"
      @update:tier-quotas="updateTierQuotas"
    />

    <!-- Mode 2: Paid Model Access Rules Editor -->
    <PaidModelRulesEditor
      v-else-if="activeTab === 'paid'"
      :rules="parsedConfig.paid_model_rules || {}"
      :available-tiers="availableQuotaTiers"
      @update:rules="updatePaidModelRules"
    />

    <!-- Mode 3: Rotator Strategy Editor -->
    <RotatorConfigEditor
      v-else-if="activeTab === 'rotator'"
      :rotator="parsedConfig.rotator || {}"
      @update:rotator="updateRotator"
    />

    <!-- Mode 4: Model Defaults Visual Form Editor -->
    <ModelDefaultsTab
      v-else-if="activeTab === 'models'"
      :model-defaults="parsedConfig.model_defaults || {}"
      :filter-keyword="filterKeyword"
      @update:model-defaults="updateModelDefaults"
    />

    <!-- Mode 5: Raw YAML Code Editor -->
    <YamlSourceEditor
      v-else
      v-model="rawYaml"
    />

    <!-- Schema Specification Dictionary Modal -->
    <SchemaDictionaryModal v-model="dictModalOpen" />
  </div>
</template>
