<script setup lang="ts">
interface Props {
  label: string
  value: string | number
  subValue?: string
  color?: 'default' | 'green' | 'amber' | 'red' | 'blue'
}

withDefaults(defineProps<Props>(), {
  subValue: '',
  color: 'default',
})
</script>

<template>
  <div class="group bg-white border border-gray-200/80 rounded-2xl p-5 shadow-xs transition-all duration-200 hover:-translate-y-0.5 hover:shadow-md hover:border-gray-300/90">
    <div class="flex items-center justify-between text-xs font-semibold text-gray-500 uppercase tracking-wider mb-2.5">
      <span>{{ label }}</span>
      <span class="p-1.5 rounded-lg bg-gray-50 group-hover:bg-gray-100/80 transition-colors">
        <slot name="icon" />
      </span>
    </div>
    <div class="flex items-baseline gap-2">
      <div
        class="text-2xl font-bold tracking-tight tabular-nums truncate max-w-full"
        :class="{
          'text-gray-900': color === 'default',
          'text-emerald-600': color === 'green',
          'text-amber-600': color === 'amber',
          'text-rose-600': color === 'red',
          'text-blue-600': color === 'blue',
        }"
      >
        {{ value }}
      </div>
      <span
        v-if="subValue"
        class="text-xs text-gray-400 font-medium tabular-nums shrink-0"
      >{{ subValue }}</span>
    </div>
  </div>
</template>
