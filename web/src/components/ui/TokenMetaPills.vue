<script setup lang="ts">
import { Brain, Database } from 'lucide-vue-next'

withDefaults(
  defineProps<{
    reasoningTokens?: number
    cachedTokens?: number
    labeled?: boolean
  }>(),
  {
    reasoningTokens: 0,
    cachedTokens: 0,
    labeled: false,
  },
)
</script>

<template>
  <div
    v-if="reasoningTokens > 0 || cachedTokens > 0"
    class="flex items-center flex-wrap font-mono text-[10px]"
    :class="labeled ? 'gap-2 font-normal' : 'gap-1.5'"
  >
    <span
      v-if="reasoningTokens > 0"
      class="inline-flex items-center gap-0.5 text-purple-700 bg-purple-50 px-1.5 py-0.5 rounded"
      :class="labeled ? '' : 'border border-purple-200/50'"
      title="思考推理 Token"
    >
      <Brain class="w-2.5 h-2.5" />
      <span v-if="labeled">思考: {{ reasoningTokens.toLocaleString() }}</span>
      <span v-else>{{ reasoningTokens.toLocaleString() }}</span>
    </span>
    <span
      v-if="cachedTokens > 0"
      class="inline-flex items-center gap-0.5 text-teal-700 bg-teal-50 px-1.5 py-0.5 rounded"
      :class="labeled ? '' : 'border border-teal-200/50'"
      title="命中缓存 Token"
    >
      <Database class="w-2.5 h-2.5" />
      <span v-if="labeled">缓存: {{ cachedTokens.toLocaleString() }}</span>
      <span v-else>{{ cachedTokens.toLocaleString() }}</span>
    </span>
  </div>
</template>
