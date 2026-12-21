<script setup lang="ts">
import type { Component } from 'vue'
import type { EditorTab } from './useConfigYaml.ts'
import Button from '@/components/ui/Button.vue'
import {
  FileCode,
  SlidersHorizontal,
  Save,
  RotateCcw,
  BookOpen,
  Gauge,
  ShieldCheck,
  Repeat,
} from 'lucide-vue-next'

defineProps<{
  activeTab: EditorTab
  saving: boolean
  resetting: boolean
}>()

const emit = defineEmits<{
  'switch-tab': [tab: EditorTab]
  'open-dict': []
  reset: []
  save: []
}>()

const TABS: { key: EditorTab; label: string; icon: Component }[] = [
  { key: 'quotas', label: '订阅额度', icon: Gauge },
  { key: 'paid', label: '付费准入', icon: ShieldCheck },
  { key: 'rotator', label: '调度策略', icon: Repeat },
  { key: 'models', label: '模型规则', icon: SlidersHorizontal },
  { key: 'yaml', label: 'YAML 源码', icon: FileCode },
]
</script>

<template>
  <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-4 border-b border-gray-100 pb-5">
    <div>
      <div class="flex items-center gap-2">
        <SlidersHorizontal class="w-4 h-4 text-brand-600" />
        <h3 class="font-bold text-gray-900 text-sm">
          调度、额度与模型规则配置 (config.yaml)
        </h3>
      </div>
    </div>

    <div class="flex items-center gap-2 flex-wrap">
      <Button
        variant="secondary"
        size="sm"
        title="查看所有配置项详细规范与推荐说明"
        @click="emit('open-dict')"
      >
        <BookOpen class="w-3.5 h-3.5 text-brand-600" />
        <span>参数规范字典</span>
      </Button>

      <div class="flex items-center bg-gray-100 p-1 rounded-xl text-xs font-medium flex-wrap gap-0.5">
        <button
          v-for="tab in TABS"
          :key="tab.key"
          type="button"
          class="px-2.5 py-1.5 rounded-lg transition-all flex items-center gap-1.5 cursor-pointer"
          :class="activeTab === tab.key ? 'bg-white text-brand-700 shadow-2xs font-semibold' : 'text-gray-600 hover:text-gray-900'"
          @click="emit('switch-tab', tab.key)"
        >
          <component
            :is="tab.icon"
            class="w-3.5 h-3.5"
          />
          <span>{{ tab.label }}</span>
        </button>
      </div>

      <Button
        variant="ghost"
        size="sm"
        :loading="resetting"
        title="恢复当前标签页为官方推荐配置"
        @click="emit('reset')"
      >
        <RotateCcw class="w-3.5 h-3.5" />
        <span class="hidden md:inline">恢复默认</span>
      </Button>

      <Button
        variant="primary"
        size="sm"
        :loading="saving"
        @click="emit('save')"
      >
        <Save class="w-3.5 h-3.5" />
        <span>保存并热重载</span>
      </Button>
    </div>
  </div>
</template>
