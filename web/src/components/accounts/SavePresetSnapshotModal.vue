<script setup lang="ts">
import { ref } from 'vue'
import { useAccountsStore } from '@/stores/accounts.ts'
import Modal from '@/components/ui/Modal.vue'
import Button from '@/components/ui/Button.vue'
import { Check } from 'lucide-vue-next'

defineProps<{
  modelValue: boolean
  enabledCount: number
}>()

const emit = defineEmits<{
  'update:modelValue': [val: boolean]
}>()

const accountsStore = useAccountsStore()
const snapshotName = ref('')
const snapshotDesc = ref('')

async function handleSaveSnapshot() {
  if (!snapshotName.value.trim()) return
  const created = await accountsStore.createSnapshotPreset(
    snapshotName.value.trim(),
    snapshotDesc.value.trim(),
  )
  if (created) {
    snapshotName.value = ''
    snapshotDesc.value = ''
    emit('update:modelValue', false)
  }
}
</script>

<template>
  <Modal
    :model-value="modelValue"
    title="保存账号预设"
    max-width="md"
    @update:model-value="emit('update:modelValue', $event)"
  >
    <div class="space-y-4">
      <div class="p-2.5 bg-brand-50/70 border border-brand-200/60 rounded-xl text-xs text-brand-900">
        当前方案将包含 <strong>{{ enabledCount }}</strong> 个已启用账号
      </div>
      <div class="space-y-3 text-xs">
        <div>
          <label class="block font-medium text-gray-700 mb-1">方案名称</label>
          <input
            v-model="snapshotName"
            type="text"
            placeholder="如：白班专属池、低延迟优先等"
            class="w-full px-3 py-2 border border-gray-200 rounded-lg focus:outline-none focus:ring-2 focus:ring-brand-500 font-sans"
          >
        </div>
        <div>
          <label class="block font-medium text-gray-700 mb-1">方案备注（可选）</label>
          <input
            v-model="snapshotDesc"
            type="text"
            placeholder="说明此方案的适用场景"
            class="w-full px-3 py-2 border border-gray-200 rounded-lg focus:outline-none focus:ring-2 focus:ring-brand-500 font-sans"
          >
        </div>
      </div>
    </div>

    <template #footer>
      <Button
        variant="outline"
        size="sm"
        @click="emit('update:modelValue', false)"
      >
        取消
      </Button>
      <Button
        variant="primary"
        size="sm"
        :disabled="!snapshotName.trim()"
        @click="handleSaveSnapshot"
      >
        <Check class="w-3.5 h-3.5" />
        <span>确认保存</span>
      </Button>
    </template>
  </Modal>
</template>
