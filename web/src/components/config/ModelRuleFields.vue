<script setup lang="ts">
import type {
  GenerationConfigDefaults,
  ModelOverrideItem,
  ModelProfileItem,
  SafetySettingsMap,
} from './types.ts'
import {
  IMAGE_MODE_OPTIONS,
  MEDIA_RESOLUTION_OPTIONS,
  THINKING_LEVEL_OPTIONS,
  TOOL_SUGGESTIONS,
} from './constants.ts'
import ConfigSafetyGrid from './ConfigSafetyGrid.vue'
import ConfigSelect from './ConfigSelect.vue'
import ConfigSwitch from './ConfigSwitch.vue'
import ConfigTagList from './ConfigTagList.vue'
import FieldHelpTip from './FieldHelpTip.vue'
import { Cpu, Wrench } from 'lucide-vue-next'

type ModelRuleShape = ModelOverrideItem | ModelProfileItem

const props = withDefaults(
  defineProps<{
    modelValue: ModelRuleShape
    showImageSwitch?: boolean
    toolsTitle?: string
    toolsLabel?: string
    toolsDescription?: string
    genTitle?: string
    clearIndexesDescription?: string
    omitEmptyGenDefaults?: boolean
  }>(),
  {
    showImageSwitch: true,
    toolsTitle: '默认内置工具',
    toolsLabel: '已启用的默认工具',
    toolsDescription: '客户端未显式传 tools 时，默认自动挂载的工具',
    genTitle: '生成参数默认值',
    clearIndexesDescription: '发送前清除的 wire 数组索引 (如 7, 13, 17)',
    omitEmptyGenDefaults: false,
  }
)

const emit = defineEmits<{
  'update:field': [key: keyof ModelOverrideItem, val: ModelOverrideItem[keyof ModelOverrideItem]]
}>()

function updateField<K extends keyof ModelOverrideItem>(key: K, val: ModelOverrideItem[K]) {
  emit('update:field', key, val)
}

function updateGenField(key: keyof GenerationConfigDefaults, val: unknown) {
  const nextGen: Record<string, unknown> = {
    ...(props.modelValue.generation_config_defaults || {}),
  }
  if (props.omitEmptyGenDefaults && (val === null || val === undefined)) {
    delete nextGen[key]
  } else {
    nextGen[key] = val
  }
  const hasKeys = Object.keys(nextGen).length > 0
  updateField(
    'generation_config_defaults',
    props.omitEmptyGenDefaults && !hasKeys ? undefined : (nextGen as GenerationConfigDefaults)
  )
}

function updateThinkingLevel(level: string | null) {
  const currentGen = { ...(props.modelValue.generation_config_defaults || {}) }
  if (level === null) {
    if (props.omitEmptyGenDefaults) {
      delete currentGen.thinking_config
      updateField(
        'generation_config_defaults',
        Object.keys(currentGen).length ? currentGen : undefined
      )
    } else {
      updateGenField('thinking_config', null)
    }
    return
  }
  const prevThinking = currentGen.thinking_config || { mode: 1 }
  updateGenField('thinking_config', {
    ...prevThinking,
    level: level as NonNullable<GenerationConfigDefaults['thinking_config']>['level'],
  })
}
</script>

<template>
  <div class="space-y-4">
    <div
      v-if="showImageSwitch"
      class="flex items-center gap-1.5"
    >
      <div class="flex-1">
        <ConfigSwitch
          :model-value="Boolean(modelValue.is_image_model)"
          label="作为生图模型 (is_image_model)"
          description="启用多模态图片编码与生图处理管线"
          @update:model-value="updateField('is_image_model', $event)"
        />
      </div>
      <FieldHelpTip
        schema-key="profile.is_image_model"
        class="shrink-0"
      />
    </div>

    <!-- Default Tools -->
    <div class="p-3.5 bg-gray-50/70 border border-gray-200/70 rounded-xl space-y-2">
      <div class="flex items-center justify-between">
        <div class="flex items-center gap-2 text-xs font-bold text-gray-800">
          <Wrench class="w-4 h-4 text-brand-600" />
          <span>{{ toolsTitle }}</span>
        </div>
        <FieldHelpTip schema-key="profile.default_tools" />
      </div>
      <ConfigTagList
        :model-value="modelValue.default_tools || []"
        :label="toolsLabel"
        :description="toolsDescription"
        :suggestions="TOOL_SUGGESTIONS"
        @update:model-value="updateField('default_tools', $event as string[])"
      />
    </div>

    <!-- Generation Config Defaults -->
    <div class="p-3.5 bg-gray-50/70 border border-gray-200/70 rounded-xl space-y-3">
      <div class="flex items-center justify-between">
        <div class="flex items-center gap-2 text-xs font-bold text-gray-800">
          <Cpu class="w-4 h-4 text-brand-600" />
          <span>{{ genTitle }}</span>
        </div>
        <FieldHelpTip schema-key="generation.defaults" />
      </div>

      <div class="grid grid-cols-1 sm:grid-cols-2 md:grid-cols-3 gap-3">
        <div class="flex items-center gap-1.5">
          <div class="flex-1">
            <ConfigSelect
              :model-value="modelValue.generation_config_defaults?.image_output_mode"
              label="图片输出模式"
              :options="IMAGE_MODE_OPTIONS"
              @update:model-value="updateGenField('image_output_mode', $event as string | null)"
            />
          </div>
          <FieldHelpTip
            schema-key="generation.image_output_mode"
            class="mt-4 shrink-0"
          />
        </div>

        <div class="flex items-center gap-1.5">
          <div class="flex-1">
            <ConfigSelect
              :model-value="modelValue.generation_config_defaults?.thinking_config?.level"
              label="思考强度等级"
              :options="THINKING_LEVEL_OPTIONS"
              @update:model-value="updateThinkingLevel($event as string | null)"
            />
          </div>
          <FieldHelpTip
            schema-key="generation.thinking_level"
            class="mt-4 shrink-0"
          />
        </div>

        <div class="flex items-center gap-1.5">
          <div class="flex-1">
            <ConfigSelect
              :model-value="modelValue.generation_config_defaults?.media_resolution"
              label="多模态输入分辨率"
              :options="MEDIA_RESOLUTION_OPTIONS"
              @update:model-value="updateGenField('media_resolution', $event)"
            />
          </div>
          <FieldHelpTip
            schema-key="generation.media_resolution"
            class="mt-4 shrink-0"
          />
        </div>
      </div>

      <div class="grid grid-cols-1 sm:grid-cols-2 gap-3 pt-1">
        <div class="flex items-center gap-1.5">
          <div class="flex-1">
            <ConfigSwitch
              :model-value="Boolean(modelValue.drop_unsupported_params)"
              label="自动过滤不支持的参数"
              description="自动过滤未知安全类别与不兼容工具，避免报错"
              @update:model-value="updateField('drop_unsupported_params', $event)"
            />
          </div>
          <FieldHelpTip
            schema-key="profile.drop_unsupported_params"
            class="shrink-0"
          />
        </div>

        <div class="flex items-center gap-1.5">
          <div class="flex-1">
            <ConfigSwitch
              :model-value="Boolean(modelValue.disable_safety_settings)"
              label="完全关闭安全规则"
              description="生图模型开启以避免误拦截"
              @update:model-value="updateField('disable_safety_settings', $event)"
            />
          </div>
          <FieldHelpTip
            schema-key="safety.disable_safety_settings"
            class="shrink-0"
          />
        </div>
      </div>

      <div class="flex items-center gap-1.5 pt-1">
        <div class="flex-1">
          <ConfigTagList
            :model-value="modelValue.clear_generation_config_indexes || []"
            label="清空特定字段下标"
            :description="clearIndexesDescription"
            :is-number="true"
            placeholder="输入数字下标按回车"
            @update:model-value="updateField('clear_generation_config_indexes', $event as number[])"
          />
        </div>
        <FieldHelpTip
          schema-key="generation.clear_indexes"
          class="mt-4 shrink-0"
        />
      </div>
    </div>

    <!-- Safety Settings -->
    <div v-if="!modelValue.disable_safety_settings">
      <ConfigSafetyGrid
        :model-value="modelValue.safety_settings || {}"
        @update:model-value="updateField('safety_settings', $event as SafetySettingsMap)"
      />
    </div>
  </div>
</template>
