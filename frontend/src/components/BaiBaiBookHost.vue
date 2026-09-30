<script setup lang="ts">
import { BookOpen } from '@lucide/vue'
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'

import { api } from '../api'
import type { Plugin } from '../types'

const frame = ref<HTMLIFrameElement | null>(null)
const source = ref('')
const visible = ref(false)
const ready = ref(false)
let pendingOpen = false
let orbMoved = false
let dragOffsetX = 0
let dragOffsetY = 0
const orbPosition = reactive({ x: -1, y: -1 })
const prefs = reactive({
  showTopBar: false,
  showQuickReply: false,
  showOrb: false,
  orbImage: '',
  orbShape: 'bookmark',
  orbOpacity: 62,
  orbSize: 48,
})
const orbStyle = computed(() => ({
  '--baibai-orb-size': `${Math.max(32, Math.min(80, Number(prefs.orbSize) || 48))}px`,
  '--baibai-orb-opacity': String(Math.max(20, Math.min(100, Number(prefs.orbOpacity) || 62)) / 100),
  left: orbPosition.x >= 0 ? `${orbPosition.x}px` : undefined,
  top: orbPosition.y >= 0 ? `${orbPosition.y}px` : undefined,
  right: orbPosition.x < 0 ? '18px' : undefined,
}))

function adminUrl(plugin: Plugin): string {
  if (!plugin.admin_ui) return ''
  const path = plugin.admin_ui.split('/').map(encodeURIComponent).join('/')
  return `/api/plugins/${encodeURIComponent(plugin.id)}/assets/${path}?embedded=1&ver=${encodeURIComponent(plugin.version)}`
}

function syncPlugins(plugins: Plugin[]) {
  const plugin = plugins.find(item => item.id === 'baibai_book' && item.enabled && item.admin_ui)
  const url = plugin ? adminUrl(plugin) : ''
  if (source.value === url) return
  source.value = url
  ready.value = false
  visible.value = false
  pendingOpen = false
  prefs.showTopBar = false
  prefs.showQuickReply = false
  prefs.showOrb = false
  stopOrbDrag()
}

function pluginsChanged(event: Event) {
  syncPlugins((event as CustomEvent<Plugin[]>).detail)
}

function postOpen() {
  if (!ready.value || !frame.value?.contentWindow) return
  frame.value.contentWindow.postMessage({ type: 'catgirl:baibai-open' }, window.location.origin)
  pendingOpen = false
}

function requestOpen(url = '') {
  if (!source.value && url) source.value = url
  visible.value = true
  pendingOpen = true
  postOpen()
}

function open(event: Event) {
  const detail = (event as CustomEvent<{ url?: string }>).detail
  requestOpen(detail?.url)
}

function openFromHostControl() {
  if (orbMoved) {
    orbMoved = false
    return
  }
  requestOpen()
}

function closeFromBackdrop() {
  visible.value = false
  frame.value?.contentWindow?.postMessage({ type: 'catgirl:baibai-close' }, window.location.origin)
}

function moveOrb(event: PointerEvent) {
  orbMoved = true
  const size = Math.max(32, Math.min(80, Number(prefs.orbSize) || 48))
  orbPosition.x = Math.max(8, Math.min(window.innerWidth - size - 8, event.clientX - dragOffsetX))
  orbPosition.y = Math.max(8, Math.min(window.innerHeight - size - 8, event.clientY - dragOffsetY))
}

function stopOrbDrag() {
  window.removeEventListener('pointermove', moveOrb)
  window.removeEventListener('pointerup', stopOrbDrag)
}

function startOrbDrag(event: PointerEvent) {
  const target = event.currentTarget as HTMLElement
  const box = target.getBoundingClientRect()
  dragOffsetX = event.clientX - box.left
  dragOffsetY = event.clientY - box.top
  orbMoved = false
  window.addEventListener('pointermove', moveOrb)
  window.addEventListener('pointerup', stopOrbDrag, { once: true })
}

function receive(event: MessageEvent) {
  if (event.origin !== window.location.origin || event.source !== frame.value?.contentWindow) return
  if (event.data?.type === 'catgirl:baibai-ready') {
    ready.value = true
    if (pendingOpen) postOpen()
  }
  if (event.data?.type === 'catgirl:baibai-visibility') visible.value = event.data.open === true
  if (event.data?.type === 'catgirl:baibai-prefs' && event.data.prefs && typeof event.data.prefs === 'object') {
    Object.assign(prefs, event.data.prefs)
    ;(window as typeof window & { __catgirlBaiBaiPrefs?: Record<string, unknown> }).__catgirlBaiBaiPrefs = { ...prefs }
    window.dispatchEvent(new CustomEvent('catgirl:baibai-prefs', { detail: { ...prefs } }))
  }
}

onMounted(async () => {
  window.addEventListener('catgirl:open-baibai', open)
  window.addEventListener('catgirl:plugins-changed', pluginsChanged)
  window.addEventListener('message', receive)
  try {
    syncPlugins(await api<Plugin[]>('/api/plugins'))
  } catch {}
})

onBeforeUnmount(() => {
  window.removeEventListener('catgirl:open-baibai', open)
  window.removeEventListener('catgirl:plugins-changed', pluginsChanged)
  window.removeEventListener('message', receive)
  stopOrbDrag()
})
</script>

<template>
  <Teleport v-if="prefs.showTopBar" to=".topbar-state">
    <button class="icon-button baibai-topbar-button" type="button" title="打开柏宝书" @click="openFromHostControl">
      <BookOpen :size="17" />
    </button>
  </Teleport>
  <button v-if="prefs.showQuickReply" class="baibai-quick-button" type="button" @click="openFromHostControl">
    <BookOpen :size="16" />柏宝书
  </button>
  <button
    v-if="prefs.showOrb"
    type="button"
    :class="['baibai-orb-button', `shape-${prefs.orbShape}`]"
    :style="orbStyle"
    title="打开柏宝书"
    @pointerdown="startOrbDrag"
    @click="openFromHostControl"
  >
    <img v-if="prefs.orbImage" :src="prefs.orbImage" alt="" />
    <BookOpen v-else :size="22" />
  </button>
  <button v-if="visible" class="baibai-host-backdrop" type="button" aria-label="关闭柏宝书" @click="closeFromBackdrop" />
  <iframe
    v-if="source"
    ref="frame"
    :class="['baibai-host-frame', { visible }]"
    :src="source"
    title="柏宝书"
    allow="clipboard-read; clipboard-write"
  />
</template>
