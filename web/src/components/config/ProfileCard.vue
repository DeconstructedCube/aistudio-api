<script setup lang="ts">
import { ref } from 'vue'
import type { ModelProfileItem } from './types.ts'
import ConfigSwitch from './ConfigSwitch.vue'
import ConfigInput from './ConfigInput.vue'
import ConfigTagList from './ConfigTagList.vue'
import FieldHelpTip from './FieldHelpTip.vue'
import ModelRuleFields from './ModelRuleFields.vue'
import { useConfirm } from '@/composables/useConfirm.ts'
import { ChevronDown, ChevronRight, Trash2, Layers } from 'lucide-vue-next'

const props = defineProps<{
  profile: ModelProfileItem
  index: number
}>()

const emit = defineEmits<{
  'update:profile': [val: ModelProfileItem]
  delete: []
}>()

const { confirm } = useConfirm()
const expanded = ref(true)

async function handleDelete() {
  if (await confirm({
    title: '删除规则组',
    message: `确定要删除规则组 "${props.profile.name || 'unnamed'}" 吗？`,
    confirmText: '删除',
    variant: 'danger',
  })) {
    emit('delete')
  }
}

function updateField<K extends keyof ModelProfileItem>(key: K, val: ModelProfileItem[K]) {
  emit('update:profile', { ...props.profile, [key]: val })
}
</script>

<template>
  <div class="bg-white border border-gray-200/90 rounded-2xl shadow-xs overflow-hidden transition-all">
    <!-- Header / Toggle -->
    <div
      class="px-5 py-3.5 bg-gray-50/60 border-b border-gray-100 flex items-center justify-between gap-3 cursor-pointer select-none hover:bg-gray-100/60 transition-colors"
      @click="expanded = !expanded"
    >
      <div class="flex items-center gap-2.5 min-w-0">
        <button
          type="button"
          class="text-gray-400 p-0.5 rounded hover:bg-gray-200/60 transition-colors"
        >
          <ChevronDown
            v-if="expanded"
            class="w-4 h-4"
          />
          <ChevronRight
            v-else
            class="w-4 h-4"
          />
        </button>

        <div class="w-6 h-6 rounded-lg bg-brand-500 text-white flex items-center justify-center font-bold text-xs shrink-0 shadow-2xs">
          {{ index + 1 }}
        </div>

        <div class="truncate">
          <div class="flex items-center gap-2">
            <span class="font-bold text-gray-900 text-xs font-mono">
              {{ profile.name || 'unnamed_profile' }}
            </span>
            <span
              v-if="profile.is_image_model"
              class="px-2 py-0.2 text-[10px] font-semibold rounded-full bg-purple-100 text-purple-800"
            >
              生图模型规则
            </span>
          </div>
          <div class="text-[11px] text-gray-400 font-mono flex items-center gap-2 mt-0.5 truncate">
            <span v-if="profile.match?.contains?.length">包含: {{ profile.match.contains.join(', ') }}</span>
            <span v-if="profile.match?.prefixes?.length">前缀: {{ profile.match.prefixes.join(', ') }}</span>
            <span v-if="profile.match?.exact?.length">精确: {{ profile.match.exact.join(', ') }}</span>
          </div>
        </div>
      </div>

      <div
        class="flex items-center gap-2 shrink-0"
        @click.stop
      >
        <button
          type="button"
          class="p-1.5 text-gray-400 hover:text-rose-600 hover:bg-rose-50 rounded-lg transition-colors cursor-pointer"
          title="删除该规则预设"
          @click="handleDelete"
        >
          <Trash2 class="w-4 h-4" />
        </button>
      </div>
    </div>

    <!-- Body -->
    <div
      v-if="expanded"
      class="p-5 space-y-5"
    >
      <!-- Profile Name & Image Model Toggle -->
      <div class="grid grid-cols-1 md:grid-cols-2 gap-4">
        <div class="space-y-1.5">
          <div class="flex items-center gap-1.5">
            <div class="flex-1">
              <ConfigInput
                :model-value="profile.name"
                label="规则分组名称"
                description="唯一标识"
                placeholder="例如: image_models"
                @update:model-value="updateField('name', String($event || ''))"
              />
            </div>
            <FieldHelpTip schema-key="profile.name" />
          </div>
        </div>

        <div class="flex items-center gap-1.5">
          <div class="flex-1">
            <ConfigSwitch
              :model-value="Boolean(profile.is_image_model)"
              label="作为生图模型"
              description="启用多模态图片编码与生图处理管线"
              @update:model-value="updateField('is_image_model', $event)"
            />
          </div>
          <FieldHelpTip schema-key="profile.is_image_model" />
        </div>
      </div>

      <!-- Match Conditions -->
      <div class="p-3.5 bg-gray-50/70 border border-gray-200/70 rounded-xl space-y-3">
        <div class="flex items-center justify-between">
          <div class="flex items-center gap-2 text-xs font-bold text-gray-800">
            <Layers class="w-4 h-4 text-brand-600" />
            <span>模型匹配规则</span>
          </div>
          <FieldHelpTip schema-key="match.rules" />
        </div>
        <div class="grid grid-cols-1 md:grid-cols-3 gap-3">
          <ConfigTagList
            :model-value="profile.match?.contains || []"
            label="包含关键词"
            description="如 image"
            placeholder="输入关键词并按回车"
            @update:model-value="updateField('match', { ...profile.match, contains: $event as string[] })"
          />

          <ConfigTagList
            :model-value="profile.match?.prefixes || []"
            label="前缀匹配"
            description="如 gemini-, gemma-"
            placeholder="输入前缀并按回车"
            @update:model-value="updateField('match', { ...profile.match, prefixes: $event as string[] })"
          />

          <ConfigTagList
            :model-value="profile.match?.exact || []"
            label="精确匹配"
            description="特定模型全称"
            placeholder="输入完整模型名并按回车"
            @update:model-value="updateField('match', { ...profile.match, exact: $event as string[] })"
          />
        </div>
      </div>

      <ModelRuleFields
        :model-value="profile"
        :show-image-switch="false"
        @update:field="(k, v) => updateField(k as keyof ModelProfileItem, v as never)"
      />
    </div>
  </div>
</template>
