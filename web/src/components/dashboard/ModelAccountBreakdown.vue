<script setup lang="ts">
import type { AccountBreakdownItem } from '@/types/stats.ts'
import QuotaProgressBar from '@/components/ui/QuotaProgressBar.vue'
import {
  formatCooldown,
  formatRateLimitTag,
  formatUnlockTime,
} from '@/utils/format.ts'
import { tierBadgeClass } from '@/utils/tier.ts'
import { Users } from 'lucide-vue-next'

defineProps<{
  accounts?: AccountBreakdownItem[]
}>()
</script>

<template>
  <div class="bg-white rounded-xl border border-gray-200/90 p-4 shadow-2xs space-y-3">
    <div class="flex items-center justify-between text-xs font-semibold text-gray-700">
      <span class="flex items-center gap-1.5 font-sans">
        <Users class="w-3.5 h-3.5 text-brand-600" />
        <span>各账号调用明细</span>
      </span>
    </div>

    <div
      v-if="accounts && accounts.length"
      class="overflow-x-auto"
    >
      <table class="w-full text-left text-xs border-collapse">
        <thead>
          <tr class="text-gray-400 border-b border-gray-100 pb-2">
            <th class="py-2 px-2">
              子账号 / 邮箱
            </th>
            <th class="py-2 px-2 text-center">
              索引
            </th>
            <th class="py-2 px-2 text-center">
              分组
            </th>
            <th class="py-2 px-2 text-center">
              订阅
            </th>
            <th class="py-2 px-2 text-center">
              今日请求
            </th>
            <th class="py-2 px-2 text-center">
              成功 / 429
            </th>
            <th class="py-2 px-2 text-center">
              消耗进度
            </th>
            <th class="py-2 px-2 text-right">
              状态
            </th>
          </tr>
        </thead>
        <tbody class="divide-y divide-gray-50">
          <tr
            v-for="acc in accounts"
            :key="acc.account_id"
            class="hover:bg-gray-50/60"
          >
            <td class="py-2 px-2">
              <div class="font-medium text-gray-900 truncate max-w-[180px]">
                {{ acc.email || acc.name || acc.account_id }}
              </div>
              <div class="text-[10px] text-gray-400 truncate">
                {{ acc.account_id }}
              </div>
            </td>
            <td class="py-2 px-2 text-center font-bold text-gray-600">
              u/{{ acc.auth_user }}
            </td>
            <td class="py-2 px-2 text-center">
              <span class="px-1.5 py-0.5 rounded text-[10px] bg-gray-100 text-gray-600">
                {{ acc.group }}
              </span>
            </td>
            <td class="py-2 px-2 text-center">
              <span
                class="px-1.5 py-0.5 rounded text-[10px] font-semibold"
                :class="tierBadgeClass(acc.tier)"
              >
                {{ acc.tier }}
              </span>
            </td>
            <td class="py-2 px-2 text-center font-bold text-gray-900">
              {{ acc.today_requests }}
            </td>
            <td class="py-2 px-2 text-center">
              <span class="text-emerald-600 font-semibold">{{ acc.today_success }}</span>
              <span class="text-gray-300 mx-1">/</span>
              <span :class="acc.today_rate_limited > 0 ? 'text-rose-600 font-bold' : 'text-gray-400'">
                {{ acc.today_rate_limited }}
              </span>
            </td>
            <td class="py-2 px-2 text-center">
              <QuotaProgressBar
                class="w-28 mx-auto"
                size="sm"
                :labeled="false"
                :used-requests="acc.today_requests"
                :configured-quota="acc.configured_quota"
                :quota-used-percent="acc.quota_used_percent"
                :total-tokens="acc.today_tokens"
                :configured-token-quota="acc.configured_token_quota"
                :token-quota-used-percent="acc.token_quota_used_percent"
              />
            </td>
            <td class="py-2 px-2 text-right">
              <span
                v-if="!acc.enabled"
                class="text-[10px] text-gray-400"
              >
                停用
              </span>
              <span
                v-else-if="acc.cooldown_remaining > 0"
                class="px-1.5 py-0.5 rounded text-[10px] bg-rose-50 text-rose-700 font-medium"
                :title="`预计 ${formatUnlockTime(acc.cooldown_remaining, acc.cooldown_until)} 解锁${acc.last_limit_reason ? `\n${acc.last_limit_reason}` : ''}`"
              >
                429{{ formatRateLimitTag(acc.last_limit_dimension, acc.last_limit_unit) ? ` ${formatRateLimitTag(acc.last_limit_dimension, acc.last_limit_unit)}` : '' }} ({{ formatCooldown(acc.cooldown_remaining) }})
              </span>
              <span
                v-else-if="acc.is_available"
                class="px-1.5 py-0.5 rounded text-[10px] bg-emerald-50 text-emerald-700 font-medium"
              >
                可用
              </span>
              <span
                v-else
                class="text-[10px] text-amber-600"
              >
                配额耗尽
              </span>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
    <div
      v-else
      class="text-xs text-gray-400 italic py-2 text-center"
    >
      今日尚无账号调用此模型
    </div>
  </div>
</template>
