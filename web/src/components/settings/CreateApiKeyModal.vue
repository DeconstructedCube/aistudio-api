<script setup lang="ts">
import { ref, watch } from 'vue'
import Modal from '@/components/ui/Modal.vue'
import Button from '@/components/ui/Button.vue'
import { ShieldCheck } from 'lucide-vue-next'

const props = defineProps<{
  modelValue: boolean
  creating: boolean
}>()

const emit = defineEmits<{
  'update:modelValue': [val: boolean]
  submit: [payload: { name: string; key: string }]
}>()

const newKeyName = ref('')
const customKeyValue = ref('')

watch(
  () => props.modelValue,
  (open) => {
    if (open) {
      newKeyName.value = ''
      customKeyValue.value = ''
    }
  },
)

function handleSubmit() {
  if (props.creating) return
  emit('submit', {
    name: newKeyName.value.trim(),
    key: customKeyValue.value.trim(),
  })
}
</script>

<template>
  <Modal
    :model-value="modelValue"
    title="创建新 API Key"
    @update:model-value="emit('update:modelValue', $event)"
  >
    <div class="space-y-4">
      <div class="space-y-1.5">
        <label class="block text-xs font-semibold text-gray-700 uppercase tracking-wider">
          备注名称 / 标识
        </label>
        <input
          v-model="newKeyName"
          type="text"
          placeholder="例如: dev-client、prod-backend"
          class="w-full px-3.5 py-2.5 bg-gray-50 border border-gray-200 rounded-xl text-xs outline-none focus:bg-white focus:border-brand-500 focus:ring-2 focus:ring-brand-500/20 transition-all"
        >
      </div>

      <div class="space-y-1.5">
        <label class="block text-xs font-semibold text-gray-700 uppercase tracking-wider">
          自定义密钥 <span class="text-gray-400 font-normal">(留空将自动生成)</span>
        </label>
        <input
          v-model="customKeyValue"
          type="text"
          placeholder="sk-..."
          class="w-full px-3.5 py-2.5 bg-gray-50 border border-gray-200 rounded-xl text-xs font-mono outline-none focus:bg-white focus:border-brand-500 focus:ring-2 focus:ring-brand-500/20 transition-all"
        >
      </div>
    </div>

    <template #footer>
      <Button
        variant="ghost"
        size="sm"
        :disabled="creating"
        @click="emit('update:modelValue', false)"
      >
        取消
      </Button>
      <Button
        variant="primary"
        size="sm"
        :loading="creating"
        @click="handleSubmit"
      >
        <ShieldCheck class="w-3.5 h-3.5" />
        <span>确认创建</span>
      </Button>
    </template>
  </Modal>
</template>
