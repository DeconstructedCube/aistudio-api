<script setup lang="ts">
import { ref, computed } from 'vue'
import type { ModelStatItem } from '@/types/stats.ts'
import Badge from '@/components/ui/Badge.vue'
import TokenMetaPills from '@/components/ui/TokenMetaPills.vue'
import ModelAccountBreakdown from './ModelAccountBreakdown.vue'
import { formatDate } from '@/utils/format.ts'
import { Layers, ChevronDown, ChevronRight } from 'lucide-vue-next'

const props = defineProps<{
  stats: Record<string, ModelStatItem>
}>()

const expandedModels = ref<Record<string, boolean>>({})

function toggleExpand(key: string) {
  expandedModels.value[key] = !expandedModels.value[key]
}

const statList = computed(() => {
  return Object.entries(props.stats || {}).map(([rawName, item]) => ({
    name: rawName.replace(/^models\//, ''),
    rawName,
    ...item,
  }))
})
</script>

<template>
  <div class="bg-white border border-gray-200/80 rounded-2xl shadow-xs overflow-hidden">
    <div class="px-6 py-4 border-b border-gray-100 flex items-center justify-between">
      <div class="flex items-center gap-2">
        <Layers class="w-4 h-4 text-brand-600" />
        <h3 class="font-semibold text-gray-900 text-sm">
          模型调用统计
        </h3>
      </div>
      <span class="text-xs text-gray-400 font-mono">
        {{ statList.length }} 个模型记录
      </span>
    </div>

    <div class="overflow-x-auto">
      <table class="w-full text-left border-collapse text-sm">
        <thead>
          <tr class="bg-gray-50/70 border-b border-gray-100 text-xs font-semibold text-gray-500 uppercase tracking-wider">
            <th class="py-3 px-4 w-8" />
            <th class="py-3 px-4">
              模型标识
            </th>
            <th class="py-3 px-3 text-center">
              请求数
            </th>
            <th class="py-3 px-3 text-center">
              成功
            </th>
            <th class="py-3 px-3 text-center">
              429
            </th>
            <th class="py-3 px-3 text-center">
              错误
            </th>
            <th class="py-3 px-4 text-center">
              Tokens
            </th>
            <th class="py-3 px-6 text-right">
              最后调用
            </th>
          </tr>
        </thead>
        <tbody class="divide-y divide-gray-100 font-mono text-xs">
          <template
            v-for="item in statList"
            :key="item.rawName"
          >
            <tr
              class="hover:bg-gray-50/80 transition-colors cursor-pointer"
              :class="{ 'bg-gray-50/40': expandedModels[item.rawName] }"
              @click="toggleExpand(item.rawName)"
            >
              <td class="py-3 px-3 text-center text-gray-400">
                <ChevronDown
                  v-if="expandedModels[item.rawName]"
                  class="w-4 h-4 inline"
                />
                <ChevronRight
                  v-else
                  class="w-4 h-4 inline"
                />
              </td>
              <td class="py-3.5 px-4 font-semibold text-gray-900">
                <div class="flex items-center gap-1.5">
                  <span>{{ item.name }}</span>
                  <span
                    v-if="item.account_breakdown && item.account_breakdown.length"
                    class="px-1.5 py-0.5 rounded text-[10px] bg-gray-100 text-gray-600 font-normal"
                  >
                    {{ item.account_breakdown.length }} 账号
                  </span>
                </div>
                <!-- Reasoning / Cache Pills -->
                <TokenMetaPills
                  class="mt-1"
                  labeled
                  :reasoning-tokens="item.reasoning_tokens"
                  :cached-tokens="item.cached_tokens"
                />
              </td>
              <td class="py-3.5 px-3 text-center font-medium text-gray-700">
                {{ (item.requests || 0).toLocaleString() }}
              </td>
              <td class="py-3.5 px-3 text-center">
                <Badge
                  variant="green"
                  size="sm"
                >
                  {{ (item.success || 0).toLocaleString() }}
                </Badge>
              </td>
              <td class="py-3.5 px-3 text-center">
                <Badge
                  :variant="(item.rate_limited || 0) > 0 ? 'red' : 'gray'"
                  size="sm"
                >
                  {{ (item.rate_limited || 0).toLocaleString() }}
                </Badge>
              </td>
              <td class="py-3.5 px-3 text-center">
                <span
                  class="font-medium"
                  :class="(item.errors || 0) > 0 ? 'text-rose-600 font-bold' : 'text-gray-400'"
                >
                  {{ (item.errors || 0).toLocaleString() }}
                </span>
              </td>
              <td class="py-3.5 px-4 text-center text-gray-600">
                <span :title="`Prompt: ${(item.prompt_tokens || 0).toLocaleString()} / Completion: ${(item.completion_tokens || 0).toLocaleString()}`">
                  {{ (item.total_tokens || 0).toLocaleString() }}
                </span>
              </td>
              <td class="py-3.5 px-6 text-right text-gray-500">
                {{ formatDate(item.last_used, { withSeconds: true }) }}
              </td>
            </tr>

            <!-- Accordion Sub-Drawer: Account Breakdown for this Model -->
            <tr
              v-if="expandedModels[item.rawName]"
              class="bg-gray-50/70 border-b border-gray-100"
            >
              <td
                colspan="8"
                class="p-4"
              >
                <ModelAccountBreakdown :accounts="item.account_breakdown" />
              </td>
            </tr>
          </template>

          <tr v-if="!statList.length">
            <td
              colspan="8"
              class="py-12 text-center text-gray-400 text-xs"
            >
              无调用记录
            </td>
          </tr>
        </tbody>
      </table>
    </div>
  </div>
</template>
