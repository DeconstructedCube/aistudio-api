<script lang="ts">
import type { ModelProfileItem } from './types.ts'

let profileKeyCounter = 0
const profileKeyMap = new WeakMap<ModelProfileItem, string>()

function getProfileKey(profile: ModelProfileItem): string {
  let key = profileKeyMap.get(profile)
  if (!key) {
    key = `${profile.name || 'profile'}_${++profileKeyCounter}`
    profileKeyMap.set(profile, key)
  }
  return key
}
</script>

<script setup lang="ts">
import { computed } from 'vue'
import type { ModelDefaultsConfig, ModelOverrideMap } from './types.ts'
import { DEFAULT_SAFETY_SETTINGS } from './constants.ts'
import ProfileCard from './ProfileCard.vue'
import ModelOverrideCard from './ModelOverrideCard.vue'
import ConfigSwitch from './ConfigSwitch.vue'
import FieldHelpTip from './FieldHelpTip.vue'
import Button from '@/components/ui/Button.vue'
import { Plus, Layers } from 'lucide-vue-next'

const props = defineProps<{
  modelDefaults: ModelDefaultsConfig
  filterKeyword: string
}>()

const emit = defineEmits<{
  'update:modelDefaults': [val: ModelDefaultsConfig]
}>()

const filteredProfilesWithIndex = computed(() => {
  const list = props.modelDefaults?.profiles || []
  const kw = props.filterKeyword.trim().toLowerCase()
  return list
    .map((profile, originalIndex) => ({
      profile,
      originalIndex,
      key: getProfileKey(profile),
    }))
    .filter(({ profile }) => {
      if (!kw) return true
      const inName = profile.name.toLowerCase().includes(kw)
      const inContains = profile.match?.contains?.some((c) => c.toLowerCase().includes(kw))
      const inPrefix = profile.match?.prefixes?.some((p) => p.toLowerCase().includes(kw))
      const inExact = profile.match?.exact?.some((e) => e.toLowerCase().includes(kw))
      return inName || inContains || inPrefix || inExact
    })
})

function handleAddProfile() {
  const currentProfiles = props.modelDefaults?.profiles || []
  const newProfile: ModelProfileItem = {
    name: `profile_${currentProfiles.length + 1}`,
    match: {
      prefixes: ['gemini-'],
    },
    safety_settings: { ...DEFAULT_SAFETY_SETTINGS },
    drop_unsupported_params: true,
  }
  emit('update:modelDefaults', {
    ...(props.modelDefaults || {}),
    profiles: [...currentProfiles, newProfile],
  })
}

function updateProfile(index: number, updated: ModelProfileItem) {
  const currentProfiles = [...(props.modelDefaults?.profiles || [])]
  const prev = currentProfiles[index]
  if (prev) {
    profileKeyMap.set(updated, getProfileKey(prev))
  }
  currentProfiles[index] = updated
  emit('update:modelDefaults', {
    ...(props.modelDefaults || {}),
    profiles: currentProfiles,
  })
}

function deleteProfile(index: number) {
  const currentProfiles = [...(props.modelDefaults?.profiles || [])]
  currentProfiles.splice(index, 1)
  emit('update:modelDefaults', {
    ...(props.modelDefaults || {}),
    profiles: currentProfiles,
  })
}

function updateModelsOverride(models: ModelOverrideMap) {
  emit('update:modelDefaults', {
    ...(props.modelDefaults || {}),
    models,
  })
}

function updateGlobalDropUnsupported(val: boolean) {
  emit('update:modelDefaults', {
    ...(props.modelDefaults || {}),
    drop_unsupported_params: val,
  })
}
</script>

<template>
  <div class="space-y-6">
    <!-- Global Drop Unsupported Params Switch -->
    <div class="p-4 bg-gray-50/80 border border-gray-200/80 rounded-2xl flex flex-col sm:flex-row sm:items-center justify-between gap-3">
      <div>
        <div class="text-xs font-bold text-gray-900 flex items-center gap-1.5">
          <span>全局丢弃不支持参数 (drop_unsupported_params)</span>
          <span class="text-[10px] text-brand-700 bg-brand-50 px-1.5 py-0.5 rounded font-mono border border-brand-200/60 font-semibold">全局默认</span>
          <FieldHelpTip schema-key="system.drop_unsupported_params" />
        </div>
        <p class="text-[11px] text-gray-400 mt-0.5">
          自动过滤下游客户端传入的未知安全类别（如 HARM_CATEGORY_CIVIC_INTEGRITY）或模型不支持的工具，避免 400 报错阻断
        </p>
      </div>
      <div class="shrink-0">
        <ConfigSwitch
          :model-value="Boolean(modelDefaults?.drop_unsupported_params)"
          label="启用全局自动丢弃"
          @update:model-value="updateGlobalDropUnsupported($event)"
        />
      </div>
    </div>

    <!-- Section 1: Model Profiles -->
    <div class="space-y-4">
      <div class="flex items-center justify-between border-b border-gray-100 pb-3">
        <div>
          <h4 class="text-xs font-bold text-gray-900 flex items-center gap-2">
            <Layers class="w-4 h-4 text-brand-600" />
            <span>模型分组规则 (Model Profiles)</span>
          </h4>
        </div>

        <Button
          variant="secondary"
          size="sm"
          @click="handleAddProfile"
        >
          <Plus class="w-3.5 h-3.5" />
          <span>添加规则组</span>
        </Button>
      </div>

      <div
        v-if="filteredProfilesWithIndex.length"
        class="space-y-4"
      >
        <ProfileCard
          v-for="item in filteredProfilesWithIndex"
          :key="item.key"
          :profile="item.profile"
          :index="item.originalIndex"
          @update:profile="updateProfile(item.originalIndex, $event)"
          @delete="deleteProfile(item.originalIndex)"
        />
      </div>
      <div
        v-else-if="filterKeyword.trim()"
        class="p-6 text-center text-gray-400 text-xs border border-dashed border-gray-200 rounded-2xl"
      >
        未找到匹配 "{{ filterKeyword }}" 的模型分组规则
      </div>
      <div
        v-else
        class="p-8 text-center text-gray-400 text-xs border border-dashed border-gray-200 rounded-2xl"
      >
        未配置任何模型分组规则。点击上方按钮添加规则。
      </div>
    </div>

    <!-- Section 2: Specific Model Overrides -->
    <ModelOverrideCard
      :models="modelDefaults?.models || {}"
      :filter-keyword="filterKeyword"
      @update:models="updateModelsOverride"
    />
  </div>
</template>
