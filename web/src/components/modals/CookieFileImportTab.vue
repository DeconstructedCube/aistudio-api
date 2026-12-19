<script setup lang="ts">
import { ref } from 'vue'
import { useToastStore } from '@/stores/toast.ts'
import { Upload, FolderOpen, CheckCircle2 } from 'lucide-vue-next'

const MAX_FILE_SIZE_BYTES = 5 * 1024 * 1024

defineProps<{
  content: string
  filePath: string
}>()

const emit = defineEmits<{
  'update:content': [val: string]
  'update:filePath': [val: string]
}>()

const toast = useToastStore()

const fileInputRef = ref<HTMLInputElement | null>(null)
const selectedFileName = ref('')
const selectedFileSize = ref('')
const detectedCount = ref<number | null>(null)

function onFileChange(event: Event) {
  const target = event.target as HTMLInputElement
  const file = target.files?.[0]
  if (!file) return

  if (file.size > MAX_FILE_SIZE_BYTES) {
    toast.error(`文件过大 (${(file.size / 1024 / 1024).toFixed(1)} MB)，请上传不超过 5 MB 的 JSON 文件`)
    clearSelectedFile()
    return
  }

  selectedFileName.value = file.name
  selectedFileSize.value = `${(file.size / 1024).toFixed(1)} KB`

  const reader = new FileReader()
  reader.onerror = () => {
    toast.error('读取文件失败，请检查文件权限或重试')
    clearSelectedFile()
  }
  reader.onload = (e) => {
    const text = (e.target?.result as string) || ''
    emit('update:content', text)
    try {
      const parsed = JSON.parse(text)
      if (Array.isArray(parsed)) {
        const isCookieArray =
          parsed.length > 0 &&
          typeof parsed[0] === 'object' &&
          parsed[0] !== null &&
          'name' in parsed[0] &&
          'value' in parsed[0] &&
          !('cookies' in parsed[0])
        detectedCount.value = isCookieArray ? 1 : parsed.length
      } else if (Array.isArray(parsed.cookies) || typeof parsed.cookies === 'string') {
        detectedCount.value = 1
      } else {
        const list = parsed.accounts || parsed.profiles || []
        detectedCount.value = Array.isArray(list) ? list.length : 1
      }
    } catch {
      detectedCount.value = null
    }
  }
  reader.readAsText(file)
}

function clearSelectedFile() {
  selectedFileName.value = ''
  selectedFileSize.value = ''
  detectedCount.value = null
  emit('update:content', '')
  if (fileInputRef.value) {
    fileInputRef.value.value = ''
  }
}

defineExpose({ clearSelectedFile })
</script>

<template>
  <div class="space-y-4">
    <!-- File Picker Drag & Drop Box -->
    <div
      class="border-2 border-dashed border-gray-200 hover:border-brand-400 bg-gray-50/70 hover:bg-brand-50/30 rounded-2xl p-5 text-center transition-all cursor-pointer relative"
      @click="fileInputRef?.click()"
    >
      <input
        ref="fileInputRef"
        type="file"
        accept=".json,application/json"
        class="hidden"
        @change="onFileChange"
      >
      <div
        v-if="!selectedFileName"
        class="flex flex-col items-center gap-2"
      >
        <div class="w-10 h-10 rounded-full bg-brand-100 text-brand-600 flex items-center justify-center">
          <Upload class="w-5 h-5" />
        </div>
        <div>
          <p class="text-xs font-semibold text-gray-800">
            点击选择凭据包文件 (.json)
          </p>
          <p class="text-[11px] text-gray-400 mt-0.5">
            支持批量账号凭据包 (.json) 或 Cookie JSON 数组文件
          </p>
        </div>
      </div>

      <div
        v-else
        class="flex items-center justify-between bg-white p-3 rounded-xl border border-brand-200"
      >
        <div class="flex items-center gap-2.5 text-left">
          <div class="w-8 h-8 rounded-lg bg-emerald-100 text-emerald-600 flex items-center justify-center">
            <CheckCircle2 class="w-4 h-4" />
          </div>
          <div>
            <p class="text-xs font-semibold text-gray-800">
              {{ selectedFileName }}
            </p>
            <p class="text-[11px] text-gray-400">
              大小: {{ selectedFileSize }}
              <span
                v-if="detectedCount !== null"
                class="ml-1 text-brand-600 font-medium"
              >· 识别到 {{ detectedCount }} 个账号</span>
            </p>
          </div>
        </div>
        <button
          type="button"
          class="text-xs text-gray-400 hover:text-rose-500 px-2 py-1"
          @click.stop="clearSelectedFile"
        >
          移除
        </button>
      </div>
    </div>

    <!-- Alternative: Local File Path on Server -->
    <div class="space-y-1.5">
      <label class="block text-xs font-semibold text-gray-700 uppercase tracking-wider flex items-center justify-between">
        <span class="flex items-center gap-1">
          <FolderOpen class="w-3.5 h-3.5 text-gray-500" />
          <span>直接填入本地文件绝对路径</span>
        </span>
      </label>
      <input
        :value="filePath"
        type="text"
        placeholder="data/aistudio_accounts.json"
        class="w-full px-3 py-2 bg-gray-50 border border-gray-200 rounded-xl text-xs font-mono outline-none focus:bg-white focus:border-brand-500 focus:ring-2 focus:ring-brand-500/20 transition-all"
        @input="emit('update:filePath', ($event.target as HTMLInputElement).value)"
      >
      <p class="text-[11px] text-gray-400">
        仅允许读取服务允许目录（data 目录、当前工作目录或 AISTUDIO_IMPORT_ALLOWED_DIRS）内的 .json 凭据文件。
      </p>
    </div>
  </div>
</template>
