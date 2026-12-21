<script setup lang="ts">
import type { TierQuotasConfig } from './types.ts'
import { useTierQuotas } from './useTierQuotas.ts'
import TierOverviewMatrix from './TierOverviewMatrix.vue'
import TierToolbar from './TierToolbar.vue'
import TierDefaultsCard from './TierDefaultsCard.vue'
import TierRuleCard from './TierRuleCard.vue'
import TierOverridesSection from './TierOverridesSection.vue'
import Button from '@/components/ui/Button.vue'
import { Plus, Layers } from 'lucide-vue-next'

const props = defineProps<{
  tierQuotas: TierQuotasConfig
  filterKeyword?: string
}>()

const emit = defineEmits<{
  'update:tierQuotas': [val: TierQuotasConfig]
}>()

const {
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
} = useTierQuotas(
  () => props.tierQuotas,
  () => props.filterKeyword,
  (val) => emit('update:tierQuotas', val),
)
</script>

<template>
  <div class="space-y-6">
    <TierOverviewMatrix
      :tier-quotas="tierQuotas"
      :tier-names="tierNames"
      :selected-tier="selectedTier"
      @select-tier="selectedTier = $event"
    />

    <TierToolbar
      v-model:copy-target-tier="copyTargetTier"
      v-model:new-tier-name="newTierName"
      :tier-names="tierNames"
      :selected-tier="selectedTier"
      @select-tier="selectedTier = $event"
      @copy="handleCopyTierTo"
      @add="handleAddTier"
      @delete="handleDeleteTier"
    />

    <!-- Selected Tier Defaults & Rules -->
    <div class="space-y-4">
      <TierDefaultsCard
        :selected-tier="selectedTier"
        :tier-data="currentTierData"
        @update="updateTierDefaultLimit"
      />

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
