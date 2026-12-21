<script setup lang="ts">
import type { AccountWithStats } from '@/types/accounts.ts'
import Button from '@/components/ui/Button.vue'
import { Trash2, Layers, RotateCcw, RefreshCw, Mail } from 'lucide-vue-next'

defineProps<{
  account: AccountWithStats
  active: boolean
  isEnabled: boolean
  activating?: boolean
  rotatingCookies: boolean
  detectingEmail: boolean
  hasActiveCooldown: boolean
  modelsExpanded: boolean
}>()

const emit = defineEmits<{
  activate: []
  delete: []
  clearCooldown: []
  rotateCookies: []
  detectEmail: []
  toggleModels: []
}>()
</script>

<template>
  <div class="flex items-center gap-1.5 ml-1">
    <!-- 恢复按钮 -->
    <button
      v-if="account.session_expired"
      type="button"
      class="px-2 py-0.5 text-[11px] font-medium text-rose-700 bg-rose-100 hover:bg-rose-200 rounded-lg transition-colors cursor-pointer flex items-center gap-1"
      title="解除登录态失效禁用状态并重新测试"
      @click="emit('clearCooldown')"
    >
      <RefreshCw class="w-3 h-3" />
      <span>恢复</span>
    </button>

    <Button
      v-if="!active && !account.session_expired && isEnabled"
      variant="secondary"
      size="sm"
      :loading="activating"
      @click="emit('activate')"
    >
      <span>激活</span>
    </Button>

    <button
      type="button"
      class="p-1 text-gray-400 hover:text-emerald-600 hover:bg-emerald-50 rounded-lg transition-colors cursor-pointer"
      :class="{ 'opacity-50 cursor-not-allowed': rotatingCookies }"
      title="主动轮换续期此账号及其同源子账号的 Cookie"
      :disabled="rotatingCookies"
      @click="emit('rotateCookies')"
    >
      <RefreshCw
        class="w-3.5 h-3.5"
        :class="{ 'animate-spin': rotatingCookies }"
      />
    </button>

    <button
      type="button"
      class="p-1 text-gray-400 hover:text-brand-600 hover:bg-gray-100 rounded-lg transition-colors cursor-pointer"
      :class="{ 'opacity-50 cursor-not-allowed': detectingEmail }"
      title="自动识别并记录此子账号真实邮箱与订阅类型"
      :disabled="detectingEmail"
      @click="emit('detectEmail')"
    >
      <Mail class="w-3.5 h-3.5" />
    </button>

    <button
      v-if="(hasActiveCooldown || account.is_available === false) && !account.session_expired"
      type="button"
      class="p-1 text-gray-400 hover:text-amber-600 hover:bg-amber-50 rounded-lg transition-colors cursor-pointer"
      title="清除该账号锁定"
      @click="emit('clearCooldown')"
    >
      <RotateCcw class="w-3.5 h-3.5" />
    </button>

    <button
      type="button"
      class="p-1 text-gray-400 hover:text-brand-600 hover:bg-gray-100 rounded-lg transition-colors cursor-pointer"
      :class="{ 'text-brand-600 bg-brand-50': modelsExpanded }"
      title="展开/收起模型今日配额明细"
      @click="emit('toggleModels')"
    >
      <Layers class="w-3.5 h-3.5" />
    </button>

    <button
      type="button"
      class="p-1 text-gray-300 hover:text-rose-600 hover:bg-rose-50 rounded-lg transition-colors cursor-pointer border-l border-gray-100 pl-1.5 ml-1"
      title="删除此子账号"
      @click="emit('delete')"
    >
      <Trash2 class="w-3.5 h-3.5" />
    </button>
  </div>
</template>
