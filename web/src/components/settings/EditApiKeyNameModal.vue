<script setup lang="ts">
import { ref, watch } from 'vue'
import Modal from '@/components/ui/Modal.vue'
import Button from '@/components/ui/Button.vue'

const props = defineProps<{
  modelValue: boolean
  initialName: string
  saving: boolean
}>()

const emit = defineEmits<{
  'update:modelValue': [val: boolean]
  submit: [name: string]
}>()

const editKeyNameInput = ref('')

watch(
  () => props.modelValue,
  (open) => {
    if (open) {
      editKeyNameInput.value = props.initialName
    }
  },
)

function handleSubmit() {
  const name = editKeyNameInput.value.trim()
  if (!name || props.saving) return
  emit('submit', name)
}
</script>

<template>
  <Modal
    :model-value="modelValue"
    title="修改 API Key 备注名"
    @update:model-value="emit('update:modelValue', $event)"
  >
    <div class="space-y-4">
      <div class="space-y-1.5">
        <label class="block text-xs font-semibold text-gray-700 uppercase tracking-wider">
          备注名称
        </label>
        <input
          v-model="editKeyNameInput"
          type="text"
          class="w-full px-3.5 py-2.5 bg-gray-50 border border-gray-200 rounded-xl text-xs outline-none focus:bg-white focus:border-brand-500 focus:ring-2 focus:ring-brand-500/20 transition-all"
        >
      </div>
    </div>

    <template #footer>
      <Button
        variant="ghost"
        size="sm"
        :disabled="saving"
        @click="emit('update:modelValue', false)"
      >
        取消
      </Button>
      <Button
        variant="primary"
        size="sm"
        :loading="saving"
        :disabled="!editKeyNameInput.trim() || saving"
        @click="handleSubmit"
      >
        保存修改
      </Button>
    </template>
  </Modal>
</template>
