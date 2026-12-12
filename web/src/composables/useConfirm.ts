import { ref } from 'vue'

export interface ConfirmOptions {
  title?: string
  message: string
  confirmText?: string
  cancelText?: string
  variant?: 'danger' | 'primary'
}

interface ConfirmState extends ConfirmOptions {
  open: boolean
  resolve: ((value: boolean) => void) | null
}

const state = ref<ConfirmState>({
  open: false,
  title: '确认操作',
  message: '',
  confirmText: '确认',
  cancelText: '取消',
  variant: 'primary',
  resolve: null,
})

export function useConfirm() {
  function confirmDialog(options: ConfirmOptions | string): Promise<boolean> {
    const normalized: ConfirmOptions =
      typeof options === 'string' ? { message: options } : options
    if (state.value.resolve) {
      state.value.resolve(false)
    }
    return new Promise<boolean>((resolve) => {
      state.value = {
        open: true,
        title: normalized.title || '确认操作',
        message: normalized.message,
        confirmText: normalized.confirmText || '确认',
        cancelText: normalized.cancelText || '取消',
        variant: normalized.variant || 'danger',
        resolve,
      }
    })
  }

  function settle(result: boolean) {
    const resolver = state.value.resolve
    state.value = {
      ...state.value,
      open: false,
      resolve: null,
    }
    if (resolver) {
      resolver(result)
    }
  }

  return {
    state,
    confirm: confirmDialog,
    settle,
  }
}
