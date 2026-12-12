<script setup lang="ts">
import Modal from '@/components/ui/Modal.vue'
import Button from '@/components/ui/Button.vue'
import { useConfirm } from '@/composables/useConfirm.ts'

const { state, settle } = useConfirm()
</script>

<template>
  <Modal
    :model-value="state.open"
    :title="state.title"
    max-width="sm"
    @update:model-value="!$event && settle(false)"
    @close="settle(false)"
  >
    <p class="text-sm text-gray-700 leading-relaxed whitespace-pre-line">
      {{ state.message }}
    </p>

    <template #footer>
      <Button
        variant="secondary"
        size="sm"
        @click="settle(false)"
      >
        {{ state.cancelText }}
      </Button>
      <Button
        :variant="state.variant === 'danger' ? 'danger' : 'primary'"
        size="sm"
        @click="settle(true)"
      >
        {{ state.confirmText }}
      </Button>
    </template>
  </Modal>
</template>
