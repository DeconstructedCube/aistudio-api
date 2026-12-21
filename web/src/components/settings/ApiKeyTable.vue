<script setup lang="ts">
import { ref } from 'vue'
import type { ApiKeyItem } from '@/types'
import { useClipboard } from '@/composables/useClipboard.ts'
import { formatDate } from '@/utils/format.ts'
import { Copy, Check, Eye, EyeOff, Trash2, Edit2 } from 'lucide-vue-next'

defineProps<{
  apiKeys: ApiKeyItem[]
  deletingKey: string | null
}>()

const emit = defineEmits<{
  edit: [item: ApiKeyItem]
  delete: [item: ApiKeyItem]
}>()

const visibleKeys = ref<Set<string>>(new Set())
const { copy, copied } = useClipboard()

function toggleVisibility(key: string) {
  if (visibleKeys.value.has(key)) {
    visibleKeys.value.delete(key)
  } else {
    visibleKeys.value.add(key)
  }
}

function maskKey(key: string): string {
  if (key.length <= 12) return '••••••••••••'
  return `${key.slice(0, 8)}••••••••${key.slice(-4)}`
}

function getRowKey(item: ApiKeyItem, index: number): string {
  return `${maskKey(item.key)}:${item.name}:${index}`
}

function handleCopy(key: string) {
  void copy(key, key, '已复制 API Key 到剪贴板')
}
</script>

<template>
  <div class="overflow-x-auto border border-gray-100 rounded-xl">
    <table class="w-full text-left border-collapse text-xs">
      <thead>
        <tr class="bg-gray-50 text-gray-500 font-semibold border-b border-gray-100">
          <th class="py-3 px-4">
            备注名称
          </th>
          <th class="py-3 px-4">
            API 密钥 (Token)
          </th>
          <th class="py-3 px-4">
            创建时间
          </th>
          <th class="py-3 px-4 text-right">
            操作
          </th>
        </tr>
      </thead>
      <tbody class="divide-y divide-gray-100">
        <tr
          v-for="(item, index) in apiKeys"
          :key="getRowKey(item, index)"
          class="hover:bg-gray-50/60 transition-colors"
        >
          <!-- Name / Memo -->
          <td class="py-3.5 px-4">
            <div class="flex items-center gap-1.5 font-semibold text-gray-900">
              <span>{{ item.name }}</span>
              <button
                type="button"
                class="text-gray-300 hover:text-gray-600 p-0.5 rounded cursor-pointer"
                title="修改备注名"
                @click="emit('edit', item)"
              >
                <Edit2 class="w-3 h-3" />
              </button>
            </div>
          </td>

          <!-- Secret Key with Visibility -->
          <td class="py-3.5 px-4 font-mono">
            <div class="flex items-center gap-2">
              <span class="text-gray-800 bg-gray-50 px-2 py-0.5 rounded border border-gray-200/60">
                {{ visibleKeys.has(item.key) ? item.key : maskKey(item.key) }}
              </span>

              <button
                type="button"
                class="text-gray-400 hover:text-gray-700 p-1 rounded hover:bg-gray-100 cursor-pointer"
                :title="visibleKeys.has(item.key) ? '隐藏密钥' : '显示完整密钥'"
                @click="toggleVisibility(item.key)"
              >
                <EyeOff
                  v-if="visibleKeys.has(item.key)"
                  class="w-3.5 h-3.5"
                />
                <Eye
                  v-else
                  class="w-3.5 h-3.5"
                />
              </button>

              <button
                type="button"
                class="text-gray-400 hover:text-brand-600 p-1 rounded hover:bg-brand-50 cursor-pointer"
                title="复制密钥"
                @click="handleCopy(item.key)"
              >
                <Check
                  v-if="copied === item.key"
                  class="w-3.5 h-3.5 text-emerald-500"
                />
                <Copy
                  v-else
                  class="w-3.5 h-3.5"
                />
              </button>
            </div>
          </td>

          <!-- Created At -->
          <td class="py-3.5 px-4 text-gray-400 font-mono">
            {{ item.created_at ? formatDate(item.created_at, { withSeconds: true }) : '配置文件导入' }}
          </td>

          <!-- Actions -->
          <td class="py-3.5 px-4 text-right">
            <button
              type="button"
              class="text-gray-400 hover:text-rose-600 p-1.5 rounded-lg hover:bg-rose-50 transition-colors cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed"
              title="删除 API Key"
              :disabled="deletingKey !== null"
              @click="emit('delete', item)"
            >
              <Trash2 class="w-4 h-4" />
            </button>
          </td>
        </tr>
      </tbody>
    </table>
  </div>
</template>
