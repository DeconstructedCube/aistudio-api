<script setup lang="ts">
import { Sparkles } from 'lucide-vue-next'

defineProps<{
  cookieInput: string
  namePrefix: string
  singleEmail: string
  autoProbe: boolean
}>()

const emit = defineEmits<{
  'update:cookieInput': [val: string]
  'update:namePrefix': [val: string]
  'update:singleEmail': [val: string]
  'update:autoProbe': [val: boolean]
}>()
</script>

<template>
  <div class="space-y-4">
    <div class="space-y-1.5">
      <label class="block text-xs font-semibold text-gray-700 uppercase tracking-wider flex items-center justify-between">
        <span>Cookie 数据</span>
        <span class="text-[11px] text-gray-400 font-normal">支持 JSON 数组、Netscape 或 KV 文本</span>
      </label>
      <textarea
        :value="cookieInput"
        rows="6"
        placeholder="[ { &quot;name&quot;: &quot;SAPISID&quot;, &quot;value&quot;: &quot;...&quot; }, ... ] 或&#10;SID=xxx; SSID=xxx; HSID=xxx; SAPISID=xxx; ..."
        class="w-full p-3 font-mono text-xs bg-gray-50 border border-gray-200 rounded-xl outline-none focus:bg-white focus:border-brand-500 focus:ring-2 focus:ring-brand-500/20 transition-all"
        @input="emit('update:cookieInput', ($event.target as HTMLTextAreaElement).value)"
      />
    </div>

    <!-- Auto Probe Toggle -->
    <label class="flex items-start gap-3 p-3 bg-brand-50/50 rounded-xl border border-brand-200/60 cursor-pointer select-none">
      <input
        :checked="autoProbe"
        type="checkbox"
        class="mt-0.5 rounded text-brand-600 focus:ring-brand-500 focus:ring-offset-0"
        @change="emit('update:autoProbe', ($event.target as HTMLInputElement).checked)"
      >
      <div class="flex-1 text-xs">
        <div class="font-semibold text-brand-900 flex items-center gap-1.5">
          <Sparkles class="w-3.5 h-3.5 text-brand-600" />
          <span>递归探测多身份登录账号 (u/0, u/1, u/2...)</span>
        </div>
        <div class="text-brand-700/80 mt-0.5">
          针对包含多登录身份的凭据，自动探测全部有效子账号并建立独立配置。
        </div>
      </div>
    </label>

    <!-- Account Name / Email Inputs -->
    <div class="grid grid-cols-1 sm:grid-cols-2 gap-3">
      <div class="space-y-1.5">
        <label class="block text-xs font-semibold text-gray-700 uppercase tracking-wider">
          账号名称前缀 <span class="text-gray-400 font-normal">(可选)</span>
        </label>
        <input
          :value="namePrefix"
          type="text"
          placeholder="Google Account"
          class="w-full px-3 py-2 bg-gray-50 border border-gray-200 rounded-xl text-xs outline-none focus:bg-white focus:border-brand-500 focus:ring-2 focus:ring-brand-500/20 transition-all"
          @input="emit('update:namePrefix', ($event.target as HTMLInputElement).value)"
        >
      </div>

      <div
        v-if="!autoProbe"
        class="space-y-1.5"
      >
        <label class="block text-xs font-semibold text-gray-700 uppercase tracking-wider">
          邮箱地址 <span class="text-gray-400 font-normal">(可选)</span>
        </label>
        <input
          :value="singleEmail"
          type="email"
          placeholder="user@gmail.com"
          class="w-full px-3 py-2 bg-gray-50 border border-gray-200 rounded-xl text-xs outline-none focus:bg-white focus:border-brand-500 focus:ring-2 focus:ring-brand-500/20 transition-all"
          @input="emit('update:singleEmail', ($event.target as HTMLInputElement).value)"
        >
      </div>
    </div>
  </div>
</template>
