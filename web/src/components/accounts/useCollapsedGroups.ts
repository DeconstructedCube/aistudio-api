import { ref, onMounted } from 'vue'

const STORAGE_COLLAPSED_KEY = 'aistudio_collapsed_cookie_ids'

export function useCollapsedGroups() {
  const collapsedCookieIds = ref<Set<string>>(new Set())

  onMounted(() => {
    try {
      const raw = localStorage.getItem(STORAGE_COLLAPSED_KEY)
      if (raw) {
        const parsed: unknown = JSON.parse(raw)
        if (Array.isArray(parsed)) {
          collapsedCookieIds.value = new Set(parsed.map((item) => String(item)))
        }
      }
    } catch {
      // ignore
    }
  })

  function saveCollapsedState(set: Set<string>) {
    try {
      localStorage.setItem(STORAGE_COLLAPSED_KEY, JSON.stringify(Array.from(set)))
    } catch {
      // ignore
    }
  }

  function isGroupCollapsed(cid: string): boolean {
    return collapsedCookieIds.value.has(cid)
  }

  function toggleCookieGroup(cid: string) {
    const next = new Set(collapsedCookieIds.value)
    if (next.has(cid)) {
      next.delete(cid)
    } else {
      next.add(cid)
    }
    collapsedCookieIds.value = next
    saveCollapsedState(next)
  }

  function expandAll() {
    collapsedCookieIds.value = new Set()
    saveCollapsedState(collapsedCookieIds.value)
  }

  function collapseAll(groupIds: string[]) {
    collapsedCookieIds.value = new Set(groupIds)
    saveCollapsedState(collapsedCookieIds.value)
  }

  return {
    collapsedCookieIds,
    isGroupCollapsed,
    toggleCookieGroup,
    expandAll,
    collapseAll,
  }
}
