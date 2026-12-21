<script setup lang="ts">
import { computed } from 'vue'
import type { AccountWithStats } from '@/types/accounts.ts'
import type { ModelDailyDetail } from '@/types/rotation.ts'
import QuotaProgressBar from '@/components/ui/QuotaProgressBar.vue'
import TokenMetaPills from '@/components/ui/TokenMetaPills.vue'
import {
  formatCooldown,
  formatDate,
  formatRateLimitTag,
  formatUnlockTime,
} from '@/utils/format.ts'
import { Flame, RotateCcw } from 'lucide-vue-next'

const props = defineProps<{
  account: AccountWithStats
}>()

const emit = defineEmits<{
  clearModel: [model: string]
}>()

interface NormalizedModelEntry {
  key: string
  displayName: string
  reqCount: number
  detail: ModelDailyDetail | null
  cooldownSec: number
  cooldownLabel: string
  dripMode: boolean
  rateLimitedCount: number
}

const modelEntries = computed<NormalizedModelEntry[]>(() => {
  const requests = props.account.model_requests || {}
  const today = props.account.today_models || {}
  const cooldowns = props.account.model_cooldowns || {}
  const drips = props.account.model_drip_mode || {}
  const rateLimited = props.account.model_rate_limited || {}
  return Object.entries(requests).map(([key, reqCount]) => {
    const detail = today[key] || null
    const cooldownSec = cooldowns[key] || 0
    const tag = formatRateLimitTag(detail?.last_limit_dimension, detail?.last_limit_unit)
    return {
      key,
      displayName: key.replace(/^models\//, ''),
      reqCount,
      detail,
      cooldownSec,
      cooldownLabel: `429 ${tag ? `${tag} ` : ''}${formatCooldown(cooldownSec)}`,
      dripMode: Boolean(drips[key]),
      rateLimitedCount: rateLimited[key] || 0,
    }
  })
})
</script>

<template>
  <div class="mt-3 pt-3 border-t border-gray-100 space-y-2 bg-gray-50/80 p-3.5 rounded-xl">
    <div class="flex items-center justify-between text-[11px] font-semibold text-gray-700">
      <span class="flex items-center gap-1.5">
        <Flame class="w-3.5 h-3.5 text-amber-500" />
        <span>各模型今日调用与配额</span>
      </span>
      <span class="text-gray-400 font-normal font-mono">
        最后调用: {{ formatDate(account.last_used) }}
      </span>
    </div>

    <div
      v-if="modelEntries.length"
      class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-2.5 pt-1"
    >
      <div
        v-for="entry in modelEntries"
        :key="entry.key"
        class="p-3 bg-white rounded-xl border border-gray-200/90 flex flex-col justify-between text-xs shadow-2xs gap-2"
      >
        <div>
          <div class="flex items-center justify-between gap-1 font-mono">
            <span
              class="font-semibold text-gray-900 truncate text-[11px]"
              :title="entry.key"
            >
              {{ entry.displayName }}
            </span>
            <div class="shrink-0 flex items-center gap-1">
              <button
                v-if="entry.cooldownSec > 0"
                type="button"
                class="px-1.5 py-0.5 rounded text-[10px] font-medium bg-rose-50 text-rose-700 hover:bg-rose-100 border border-rose-200 cursor-pointer flex items-center gap-0.5"
                :title="`点击解除该模型 429 冷却${entry.detail?.cooldown_until ? ` · 解锁于 ${formatUnlockTime(entry.cooldownSec, entry.detail.cooldown_until)}` : ''}${entry.detail?.last_limit_reason ? `\n${entry.detail.last_limit_reason}` : ''}`"
                @click="emit('clearModel', entry.key)"
              >
                <RotateCcw class="w-2.5 h-2.5" />
                <span>{{ entry.cooldownLabel }}</span>
              </button>
              <span
                v-else-if="entry.dripMode"
                class="px-1.5 py-0.5 rounded text-[10px] font-semibold bg-blue-50 text-blue-700 border border-blue-200"
              >
                滴灌
              </span>
              <span
                v-else-if="entry.rateLimitedCount > 0"
                class="px-1.5 py-0.5 rounded text-[10px] font-semibold bg-amber-50 text-amber-700 border border-amber-200"
              >
                429: {{ entry.rateLimitedCount }}
              </span>
              <span
                v-else
                class="px-1.5 py-0.5 rounded text-[10px] font-semibold bg-emerald-50 text-emerald-700 border border-emerald-200"
              >
                就绪
              </span>
            </div>
          </div>

          <!-- Usage & Quota Progress Bar -->
          <QuotaProgressBar
            v-if="entry.detail"
            class="mt-2"
            :used-requests="entry.reqCount"
            :configured-quota="entry.detail.configured_quota"
            :quota-used-percent="entry.detail.quota_used_percent"
            :total-tokens="entry.detail.total_tokens"
            :configured-token-quota="entry.detail.configured_token_quota"
            :token-quota-used-percent="entry.detail.token_quota_used_percent"
          />
          <div
            v-else
            class="mt-1.5 text-[10px] text-gray-500 font-mono"
          >
            今日调用: <strong>{{ entry.reqCount }}</strong> 次
          </div>

          <div
            v-if="entry.detail && entry.detail.cooldown_remaining > 0"
            class="mt-2 px-2 py-1 rounded-lg bg-rose-50/70 border border-rose-200/70 text-[10px] text-rose-700 space-y-0.5"
          >
            <div class="flex items-center justify-between font-mono font-medium">
              <span>预计 {{ formatUnlockTime(entry.detail.cooldown_remaining, entry.detail.cooldown_until) }} 解锁</span>
              <span v-if="entry.detail.last_limit_unit">
                {{ entry.detail.last_limit_unit }}<template v-if="entry.detail.last_limit_value !== null && entry.detail.last_limit_value !== undefined">({{ entry.detail.last_limit_value }})</template>
              </span>
            </div>
            <p
              v-if="entry.detail.last_limit_reason"
              class="text-[10px] text-rose-600/90 truncate font-sans"
              :title="entry.detail.last_limit_reason"
            >
              {{ entry.detail.last_limit_reason }}
            </p>
          </div>
        </div>

        <!-- Token breakdown pills if available -->
        <TokenMetaPills
          v-if="entry.detail && (entry.detail.reasoning_tokens > 0 || entry.detail.cached_tokens > 0)"
          class="pt-1.5 border-t border-gray-100"
          :reasoning-tokens="entry.detail.reasoning_tokens"
          :cached-tokens="entry.detail.cached_tokens"
        />
      </div>
    </div>
    <div
      v-else
      class="text-[11px] text-gray-400 italic py-1"
    >
      今日暂无模型调用记录
    </div>
  </div>
</template>
