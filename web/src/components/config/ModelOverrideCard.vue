<script setup lang="ts">
import { ref, computed } from 'vue'
import type { ModelOverrideMap, ModelOverrideItem } from './types.ts'
import ModelRuleFields from './ModelRuleFields.vue'
import Button from '@/components/ui/Button.vue'
import { useConfirm } from '@/composables/useConfirm.ts'
import { Plus, Trash2, ChevronDown, ChevronRight, Layers } from 'lucide-vue-next'

const props = defineProps<{
  models: ModelOverrideMap
  filterKeyword?: string
}>()

const emit = defineEmits<{
  'update:models': [val: ModelOverrideMap]
}>()

const { confirm } = useConfirm()
const newModelName = ref('')
const expandedMap = ref<Record<string, boolean>>({})

const visibleModels = computed<ModelOverrideMap>(() => {
  const allModels = props.models || {}
  const kw = (props.filterKeyword || '').trim().toLowerCase()
  if (!kw) return allModels
  const result: ModelOverrideMap = {}
  for (const [key, val] of Object.entries(allModels)) {
    if (key.toLowerCase().includes(kw)) {
      result[key] = val
    }
  }
  return result
})

function toggleExpand(modelKey: string) {
  expandedMap.value[modelKey] = !expandedMap.value[modelKey]
}

function handleAddModel() {
  const name = newModelName.value.trim().toLowerCase().replace(/^models\//, '')
  if (!name) return

  const next: ModelOverrideMap = { ...(props.models || {}) }
  if (!next[name]) {
    next[name] = {}
    expandedMap.value[name] = true
    emit('update:models', next)
  }
  newModelName.value = ''
}

async function handleDeleteModel(modelKey: string) {
  if (await confirm({
    title: '删除模型覆盖',
    message: `确定要删除模型 "${modelKey}" 的专用覆盖规则吗？`,
    confirmText: '删除',
    variant: 'danger',
  })) {
    const next: ModelOverrideMap = { ...(props.models || {}) }
    delete next[modelKey]
    emit('update:models', next)
  }
}

function updateModelField<K extends keyof ModelOverrideItem>(
  modelKey: string,
  field: K,
  val: ModelOverrideItem[K],
) {
  const next: ModelOverrideMap = { ...(props.models || {}) }
  const current = next[modelKey] || {}
  next[modelKey] = { ...current, [field]: val }
  emit('update:models', next)
}
</script>

<template>
  <div class="space-y-4">
    <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-3 border-b border-gray-100 pb-3">
      <div>
        <h4 class="text-xs font-bold text-gray-900 flex items-center gap-2">
          <Layers class="w-4 h-4 text-brand-600" />
          <span>单模型覆盖规则 (Model Overrides)</span>
        </h4>
      </div>

      <!-- Add Input -->
      <div class="flex items-center gap-2">
        <input
          v-model="newModelName"
          type="text"
          placeholder="例如: gemini-3.8-flash"
          class="px-3 py-1.5 bg-gray-50 border border-gray-200 rounded-xl text-xs font-mono outline-none focus:bg-white focus:border-brand-500 focus:ring-2 focus:ring-brand-500/20"
          @keydown.enter.prevent="handleAddModel"
        >
        <Button
          variant="primary"
          size="sm"
          :disabled="!newModelName.trim()"
          @click="handleAddModel"
        >
          <Plus class="w-3.5 h-3.5" />
          <span>添加覆盖</span>
        </Button>
      </div>
    </div>

    <!-- Override List -->
    <div
      v-if="Object.keys(visibleModels).length"
      class="space-y-3"
    >
      <div
        v-for="(override, modelKey) in visibleModels"
        :key="modelKey"
        class="bg-white border border-gray-200/90 rounded-2xl shadow-xs overflow-hidden"
      >
        <!-- Header -->
        <div
          class="px-4 py-3 bg-gray-50/70 border-b border-gray-100 flex items-center justify-between gap-3 cursor-pointer select-none hover:bg-gray-100/60 transition-colors"
          @click="toggleExpand(String(modelKey))"
        >
          <div class="flex items-center gap-2 font-mono text-xs font-bold text-gray-900">
            <button
              type="button"
              class="text-gray-400 p-0.5"
            >
              <ChevronDown
                v-if="expandedMap[String(modelKey)]"
                class="w-4 h-4"
              />
              <ChevronRight
                v-else
                class="w-4 h-4"
              />
            </button>
            <span class="text-brand-700 bg-brand-50 px-2 py-0.5 rounded border border-brand-200/60">
              {{ modelKey }}
            </span>
            <span
              v-if="override.is_image_model"
              class="px-2 py-0.2 text-[10px] font-semibold rounded-full bg-purple-100 text-purple-800"
            >
              生图模型
            </span>
          </div>

          <button
            type="button"
            class="p-1.5 text-gray-400 hover:text-rose-600 hover:bg-rose-50 rounded-lg transition-colors cursor-pointer"
            title="删除此模型覆盖"
            @click.stop="handleDeleteModel(String(modelKey))"
          >
            <Trash2 class="w-4 h-4" />
          </button>
        </div>

        <!-- Body -->
        <div
          v-if="expandedMap[String(modelKey)]"
          class="p-4"
        >
          <ModelRuleFields
            :model-value="override"
            tools-title="模型专用工具"
            tools-label="覆盖通用 profile 的工具列表"
            tools-description="客户端未显式传 tools 时挂载的专用工具"
            gen-title="生成参数覆盖"
            clear-indexes-description="针对该模型发送前清除的 wire 数组索引 (如 7, 13, 17)"
            :omit-empty-gen-defaults="true"
            @update:field="(k, v) => updateModelField(String(modelKey), k, v)"
          />
        </div>
      </div>
    </div>

    <div
      v-else-if="filterKeyword?.trim() && Object.keys(models || {}).length"
      class="p-6 text-center text-gray-400 text-xs border border-dashed border-gray-200 rounded-2xl"
    >
      未找到匹配 "{{ filterKeyword }}" 的单模型覆盖规则
    </div>
    <div
      v-else
      class="p-8 text-center text-gray-400 text-xs border border-dashed border-gray-200 rounded-2xl bg-gray-50/50"
    >
      暂无单模型覆盖配置，全部模型遵循上方 Profiles 分组规则。
    </div>
  </div>
</template>
