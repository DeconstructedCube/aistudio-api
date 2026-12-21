<script setup lang="ts">
import { ref, onMounted } from 'vue'
import { systemApi } from '@/api/system.ts'
import { useToastStore } from '@/stores/toast.ts'
import type { ApiKeyItem } from '@/types'
import Button from '@/components/ui/Button.vue'
import ApiKeyTable from './ApiKeyTable.vue'
import CreateApiKeyModal from './CreateApiKeyModal.vue'
import EditApiKeyNameModal from './EditApiKeyNameModal.vue'
import { useConfirm } from '@/composables/useConfirm.ts'
import { Key, Plus, AlertTriangle } from 'lucide-vue-next'

const toast = useToastStore()
const { confirm } = useConfirm()

const apiKeys = ref<ApiKeyItem[]>([])
const loading = ref(false)
const createModalOpen = ref(false)
const creating = ref(false)
const editModalOpen = ref(false)
const editingKey = ref<ApiKeyItem | null>(null)
const savingEdit = ref(false)
const deletingKey = ref<string | null>(null)

async function loadApiKeys() {
  loading.value = true
  try {
    apiKeys.value = await systemApi.listApiKeys()
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : '获取 API Key 列表失败'
    toast.error(msg)
  } finally {
    loading.value = false
  }
}

onMounted(() => {
  loadApiKeys()
})

async function handleCreateKey(payload: { name: string; key: string }) {
  creating.value = true
  try {
    const created = await systemApi.createApiKey({
      name: payload.name || 'API Key',
      key: payload.key || undefined,
    })
    toast.success(`成功创建 API Key: ${created.name}`)
    createModalOpen.value = false
    await loadApiKeys()
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : '创建 API Key 失败'
    toast.error(msg)
  } finally {
    creating.value = false
  }
}

function openEditModal(item: ApiKeyItem) {
  editingKey.value = item
  editModalOpen.value = true
}

async function handleSaveEditName(name: string) {
  if (!editingKey.value || savingEdit.value) return
  savingEdit.value = true
  try {
    await systemApi.updateApiKeyName(editingKey.value.key, { name })
    toast.success('API Key 备注名已更新')
    editModalOpen.value = false
    await loadApiKeys()
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : '更新备注失败'
    toast.error(msg)
  } finally {
    savingEdit.value = false
  }
}

async function handleDeleteKey(item: ApiKeyItem) {
  if (deletingKey.value !== null) return
  if (await confirm({
    title: '删除 API Key',
    message: `确定要删除 API Key "${item.name}" 吗？删除后使用该 Key 的客户端将无法访问。`,
    confirmText: '删除',
    variant: 'danger',
  })) {
    deletingKey.value = item.key
    try {
      await systemApi.deleteApiKey(item.key)
      toast.success('API Key 已删除')
      await loadApiKeys()
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : '删除失败'
      toast.error(msg)
    } finally {
      deletingKey.value = null
    }
  }
}
</script>

<template>
  <div class="bg-white border border-gray-200/80 rounded-2xl p-6 shadow-xs space-y-5">
    <!-- Header -->
    <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-3 border-b border-gray-100 pb-4">
      <div class="flex items-center gap-2">
        <Key class="w-4 h-4 text-brand-600" />
        <div>
          <h3 class="font-semibold text-gray-900 text-sm">
            客户端 API 密钥 (API Keys)
          </h3>
        </div>
      </div>

      <div>
        <Button
          variant="primary"
          size="sm"
          :disabled="loading"
          @click="createModalOpen = true"
        >
          <Plus class="w-3.5 h-3.5" />
          <span>创建 API Key</span>
        </Button>
      </div>
    </div>

    <!-- Status Banner -->
    <div
      v-if="!apiKeys.length"
      class="p-4 bg-amber-50/70 border border-amber-200/80 rounded-xl text-xs text-amber-900 flex items-start gap-3"
    >
      <AlertTriangle class="w-4 h-4 text-amber-600 shrink-0 mt-0.5" />
      <div>
        未配置 API Key 时接口开放访问。添加密钥后将对入站请求进行校验。
      </div>
    </div>

    <ApiKeyTable
      v-if="apiKeys.length"
      :api-keys="apiKeys"
      :deleting-key="deletingKey"
      @edit="openEditModal"
      @delete="handleDeleteKey"
    />

    <CreateApiKeyModal
      v-model="createModalOpen"
      :creating="creating"
      @submit="handleCreateKey"
    />

    <EditApiKeyNameModal
      v-model="editModalOpen"
      :initial-name="editingKey?.name || ''"
      :saving="savingEdit"
      @submit="handleSaveEditName"
    />
  </div>
</template>
