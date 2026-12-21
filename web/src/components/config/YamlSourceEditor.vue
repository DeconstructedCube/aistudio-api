<script setup lang="ts">
const props = defineProps<{
  modelValue: string
}>()

const emit = defineEmits<{
  'update:modelValue': [val: string]
}>()

function handleYamlKeydown(e: KeyboardEvent) {
  if (e.key === 'Tab') {
    e.preventDefault()
    const target = e.target as HTMLTextAreaElement
    const start = target.selectionStart
    const end = target.selectionEnd
    const val = props.modelValue
    emit('update:modelValue', val.substring(0, start) + '  ' + val.substring(end))
    requestAnimationFrame(() => {
      target.selectionStart = target.selectionEnd = start + 2
    })
  }
}
</script>

<template>
  <div class="space-y-2">
    <div class="flex items-center justify-between text-xs text-gray-400 font-mono">
      <span>config.yaml 直接编辑</span>
      <span>保存后自动热重载，无需重启进程</span>
    </div>
    <textarea
      :value="modelValue"
      rows="22"
      spellcheck="false"
      placeholder="正在加载 config.yaml..."
      class="w-full p-4 font-mono text-xs bg-gray-900 text-gray-100 rounded-xl outline-none focus:ring-2 focus:ring-brand-500 leading-relaxed shadow-inner border border-gray-800"
      @input="emit('update:modelValue', ($event.target as HTMLTextAreaElement).value)"
      @keydown="handleYamlKeydown"
    />
  </div>
</template>
