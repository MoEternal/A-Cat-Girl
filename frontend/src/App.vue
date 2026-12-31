<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { RouterLink, RouterView, useRoute } from 'vue-router'
import { Blocks, BookOpen, Bot, Contact, ImagePlus, LayoutDashboard, LogOut, MessageSquareText, Moon, Plug, Radio, ServerCog, SlidersHorizontal, Sun, UserRound, UserRoundCog } from '@lucide/vue'
import { api, AUTH_REQUIRED_EVENT, json } from './api'
import type { AuthStatus } from './types'
import AuthView from './components/AuthView.vue'
import BaiBaiBookHost from './components/BaiBaiBookHost.vue'
import { version as appVersion } from '../package.json'

type UpdateInfo = {
  current_version: string
  latest_version: string
  available: boolean
  can_update: boolean
  release_url: string
  status: string
  progress: number
  error: string
}

const route = useRoute()
const online = ref(false)
const auth = ref<AuthStatus | null>(null)
const authLoading = ref(true)
const authLoadError = ref('')
const loggingOut = ref(false)
const update = ref<UpdateInfo | null>(null)
const startingUpdate = ref(false)
const updating = computed(() => startingUpdate.value || ['downloading', 'restarting'].includes(update.value?.status ?? ''))
const versionLabel = computed(() => `v${update.value?.current_version ?? appVersion}`)
let updateTimer: ReturnType<typeof setTimeout> | undefined
const title = computed(() => String(route.meta.title ?? 'A CAT GIRL'))
const themeStorageKey = 'catgirl.console.theme-stage.v1'
const modeStorageKey = 'catgirl.console.theme-mode.v1'
const transparencyStorageKey = 'catgirl.console.transparency.v1'
const transparency = ref(60)
const backgroundStorageKey = 'catgirl.console.background.v1'
const lowPowerStorageKey = 'catgirl.console.low-power.v1'
const lowPower = ref(false)
const background = ref('')
const backgroundBusy = ref(false)
const backgroundError = ref('')
const backgroundInput = ref<HTMLInputElement | null>(null)
const announcementDialog = ref<HTMLDialogElement | null>(null)
const announcementStorageKey = 'catgirl.console.announcement.dismissed-version'
const announcementError = ref('')

function openAnnouncement() {
  announcementError.value = ''
  announcementDialog.value?.showModal()
}

function dismissAnnouncement() {
  try {
    localStorage.setItem(announcementStorageKey, appVersion)
    announcementDialog.value?.close()
  } catch {
    announcementError.value = '未能保存“不再弹出”设置，请重试或点击关闭。'
  }
}

watch(() => auth.value?.authenticated, authenticated => {
  if (!authenticated) {
    announcementDialog.value?.close()
    return
  }
  let dismissedVersion = null
  try { dismissedVersion = localStorage.getItem(announcementStorageKey) } catch {}
  if (dismissedVersion !== appVersion) openAnnouncement()
}, { flush: 'post' })

const lightMode = ref(false)
const themeStages = [
  { name: '红色', accent: '#be3030', accentRgb: '190, 48, 48', light: '#e66962', text: '#d2a6a2', textRgb: '210, 166, 162' },
  { name: '橙色', accent: '#d87a36', accentRgb: '216, 122, 54', light: '#f4ae6b', text: '#dbc1aa', textRgb: '219, 193, 170' },
  { name: '金色', accent: '#e8b84a', accentRgb: '232, 184, 74', light: '#f7d58b', text: '#d9c99f', textRgb: '217, 201, 159' },
  { name: '绿色', accent: '#469d68', accentRgb: '70, 157, 104', light: '#7ecf9a', text: '#b6d5be', textRgb: '182, 213, 190' },
  { name: '青色', accent: '#39c5bb', accentRgb: '57, 197, 187', light: '#82e4da', text: '#b1d8d4', textRgb: '177, 216, 212' },
  { name: '蓝色', accent: '#4b82ca', accentRgb: '75, 130, 202', light: '#89b5e8', text: '#b6c9df', textRgb: '182, 201, 223' },
  { name: '紫色', accent: '#8d6ac8', accentRgb: '141, 106, 200', light: '#be9de8', text: '#cabadd', textRgb: '202, 186, 221' },
  { name: '黑／白', accent: '#f0f0f0', accentRgb: '240, 240, 240', light: '#ffffff', text: '#e2e2e4', textRgb: '226, 226, 228' },
]
const themeStage = ref(1)
const currentTheme = computed(() => themeStages[themeStage.value] ?? themeStages[1])
const navigation = [
  { to: '/', label: '配置总览', icon: LayoutDashboard },
  { to: '/qq-connection', label: '账号连接', icon: Radio },
  { to: '/presets', label: '预设配置', icon: SlidersHorizontal },
  { to: '/providers', label: 'API配置', icon: ServerCog },
  { to: '/prompts', label: '提示词编辑', icon: Blocks },
  { to: '/user-personas', label: '用户人设', icon: Contact },
  { to: '/characters', label: '角色人设', icon: UserRoundCog },
  { to: '/chat-history', label: '聊天记录', icon: MessageSquareText },
  { to: '/world-books', label: '世界书', icon: BookOpen },
  { to: '/plugins', label: '插件', icon: Plug },
]

onMounted(async () => {
  try {
    const savedBackground = localStorage.getItem(backgroundStorageKey)
    lowPower.value = localStorage.getItem(lowPowerStorageKey) === 'true'
    if (savedBackground?.startsWith('data:image/')) background.value = savedBackground
    lightMode.value = localStorage.getItem(modeStorageKey) === 'light'
    const storedTransparency = localStorage.getItem(transparencyStorageKey)
    const savedTransparency = storedTransparency === null ? Number.NaN : Number(storedTransparency)
    if (Number.isInteger(savedTransparency) && savedTransparency >= 0 && savedTransparency <= 100) transparency.value = Math.round(savedTransparency / 10) * 10
    const stored = localStorage.getItem(themeStorageKey)
    const saved = stored === null ? Number.NaN : Number(stored)
    if (Number.isInteger(saved) && saved >= 0 && saved < themeStages.length) themeStage.value = saved
  } catch {}
  applyTheme(themeStage.value)
  window.addEventListener(AUTH_REQUIRED_EVENT, handleAuthRequired)
  await loadAuthStatus()
  try {
    const response = await fetch('/health')
    online.value = response.ok
  } catch {
    online.value = false
  }
})

onBeforeUnmount(() => {
  window.removeEventListener(AUTH_REQUIRED_EVENT, handleAuthRequired)
  clearTimeout(updateTimer)
})

watch(() => auth.value?.authenticated, authenticated => {
  clearTimeout(updateTimer)
  update.value = null
  if (authenticated) void checkUpdate()
})

async function checkUpdate() {
  if (!auth.value?.authenticated) return
  try {
    const info = await api<UpdateInfo>('/api/updates')
    if (!auth.value?.authenticated) return
    if (updating.value && update.value && info.current_version !== update.value.current_version) {
      window.location.reload()
      return
    }
    if (info.status === 'idle' && update.value?.error) info.error = update.value.error
    update.value = info
  } catch {}
  if (auth.value?.authenticated) updateTimer = setTimeout(checkUpdate, updating.value ? 1500 : 15 * 60 * 1000)
}

async function startUpdate() {
  if (updating.value) return
  startingUpdate.value = true
  clearTimeout(updateTimer)
  try {
    update.value = await api<UpdateInfo>('/api/updates', json('POST'))
  } catch (reason) {
    if (update.value) update.value = { ...update.value, status: 'error', error: reason instanceof Error ? reason.message : '更新失败' }
  } finally {
    startingUpdate.value = false
    if (auth.value?.authenticated) updateTimer = setTimeout(checkUpdate, 1500)
  }
}

async function loadAuthStatus() {
  authLoading.value = true
  authLoadError.value = ''
  try {
    auth.value = await api<AuthStatus>('/api/auth/status')
  } catch (reason) {
    authLoadError.value = reason instanceof Error ? reason.message : '登录状态加载失败'
  } finally {
    authLoading.value = false
  }
}

function handleAuthRequired() {
  auth.value = { setup_required: false, authenticated: false, username: '' }
}

function handleAuthenticated(status: AuthStatus) {
  auth.value = status
}

async function logout() {
  if (loggingOut.value) return
  loggingOut.value = true
  try {
    await api<void>('/api/auth/logout', json('POST'))
  } finally {
    loggingOut.value = false
    auth.value = { setup_required: false, authenticated: false, username: '' }
  }
}

function applyTheme(stage: number) {
  const theme = themeStages[stage] ?? themeStages[1]
  const monochrome = stage === themeStages.length - 1 && lightMode.value
  const accent = monochrome ? '#18181a' : theme.accent
  const rgb = (monochrome ? '24, 24, 26' : theme.accentRgb).split(',').map(Number)
  const mixInk = (amount: number) => rgb.map((value, index) => Math.round(value + ([30, 27, 24][index]! - value) * amount))
  const textRgb = lightMode.value ? mixInk(0.78).join(', ') : theme.textRgb
  const luminance = rgb.map(value => value / 255).map(value => value <= 0.04045 ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4)
  const darkAccent = luminance[0]! * 0.2126 + luminance[1]! * 0.7152 + luminance[2]! * 0.0722 < 0.179
  document.documentElement.dataset.theme = lightMode.value ? 'light' : 'dark'
  const root = document.documentElement.style
  root.setProperty('--glass-opacity', String((100 - transparency.value) / 100))
  root.setProperty('--coral', accent)
  root.setProperty('--accent', accent)
  root.setProperty('--accent-rgb', rgb.join(', '))
  root.setProperty('--accent-light', lightMode.value ? `rgb(${mixInk(0.62).join(', ')})` : theme.light)
  root.setProperty('--accent-fg', darkAccent ? '#ffffff' : '#09090c')
  root.setProperty('--text', lightMode.value ? `rgb(${textRgb})` : theme.text)
  root.setProperty('--text-rgb', textRgb)
}

function toggleMode() {
  lightMode.value = !lightMode.value
  applyTheme(themeStage.value)
  try {
    localStorage.setItem(modeStorageKey, lightMode.value ? 'light' : 'dark')
  } catch {}
}

function updateTransparency(event: Event) {
  transparency.value = Number((event.target as HTMLInputElement).value)
  document.documentElement.style.setProperty('--glass-opacity', String((100 - transparency.value) / 100))
  try {
    localStorage.setItem(transparencyStorageKey, String(transparency.value))
  } catch {}
}

async function chooseBackground(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  if (!file || backgroundBusy.value) return
  backgroundBusy.value = true
  backgroundError.value = ''
  let bitmap: ImageBitmap | undefined
  try {
    bitmap = await createImageBitmap(file)
    const scale = Math.min(1, 2560 / Math.max(bitmap.width, bitmap.height))
    const canvas = document.createElement('canvas')
    canvas.width = Math.max(1, Math.round(bitmap.width * scale))
    canvas.height = Math.max(1, Math.round(bitmap.height * scale))
    canvas.getContext('2d')!.drawImage(bitmap, 0, 0, canvas.width, canvas.height)
    const data = canvas.toDataURL('image/webp', 0.88)
    localStorage.setItem(backgroundStorageKey, data)
    background.value = data
  } catch {
    backgroundError.value = '图片未能读取或保存，请换一张图片重试。'
  } finally {
    bitmap?.close()
    backgroundBusy.value = false
  }
}

function saveLowPower() {
  try {
    localStorage.setItem(lowPowerStorageKey, String(lowPower.value))
    backgroundError.value = ''
  } catch {
    backgroundError.value = '低性能模式已切换，但未能保存设置。'
  }
}

function resetBackground() {
  try {
    localStorage.removeItem(backgroundStorageKey)
    background.value = ''
    backgroundError.value = ''
  } catch {
    backgroundError.value = '背景设置未能保存，请重试。'
  }
}

function updateTheme(event: Event) {
  setThemeStage(Number((event.target as HTMLInputElement).value))
}

function setThemeStage(value: number) {
  const stage = Math.max(0, Math.min(themeStages.length - 1, value))
  themeStage.value = stage
  applyTheme(stage)
  try {
    localStorage.setItem(themeStorageKey, String(stage))
  } catch {}
}
</script>

<template>
  <div :class="['ambient-background', { custom: background, 'low-power': lowPower }]" :style="background ? { backgroundImage: `url(${background})` } : undefined" aria-hidden="true" />
  <main v-if="authLoading || authLoadError" class="auth-screen auth-state-screen">
    <div v-if="authLoadError" class="auth-state-message">
      <strong>无法连接管理服务</strong>
      <span>{{ authLoadError }}</span>
      <button class="button secondary" type="button" @click="loadAuthStatus">重试</button>
    </div>
    <span v-else class="auth-loading-indicator" aria-label="正在加载" />
  </main>
  <AuthView
    v-else-if="!auth?.authenticated"
    :setup-required="auth?.setup_required ?? true"
    :theme-stages="themeStages"
    :theme-stage="themeStage"
    :light-mode="lightMode"
    @authenticated="handleAuthenticated"
    @theme-change="setThemeStage"
    @mode-change="toggleMode"
  />
  <div v-else class="app-shell">
    <aside class="sidebar">
      <div class="brand">
        <span class="brand-mark"><img src="/catgirl-logo.png" alt="" /></span>
        <div>
          <strong>一只猫娘</strong>
          <span>管理控制台</span>
        </div>
      </div>

      <nav class="main-nav" aria-label="主导航">
        <RouterLink v-for="item in navigation" :key="item.to" :to="item.to">
          <component :is="item.icon" :size="18" />
          <span>{{ item.label }}</span>
        </RouterLink>
      </nav>

      <div class="sidebar-footer">
        <Bot :size="18" />
        <div>
          <span class="status-line"><i :class="{ online }" />{{ online ? '服务正常' : '服务离线' }}</span>
          <small class="app-version" aria-live="polite">
            <span v-if="updating">{{ versionLabel }}（{{ update?.status === 'downloading' ? `下载 ${update.progress}%` : '更新中…' }}）</span>
            <button
              v-else-if="update?.available && update.can_update"
              class="version-link"
              type="button"
              :title="`更新至 v${update.latest_version}，完成后自动重启；保留预设、设置和聊天记录。`"
              @click="startUpdate"
            >{{ versionLabel }}（可更新）</button>
            <a v-else-if="update?.available" class="version-link" :href="update.release_url" target="_blank" rel="noopener noreferrer">{{ versionLabel }}（可更新）</a>
            <span v-else>{{ versionLabel }}</span>
            <a v-if="update?.error" class="version-link update-error" :href="update.release_url" :title="update.error" target="_blank" rel="noopener noreferrer">更新失败，GitHub 下载</a>
          </small>
        </div>
      </div>
    </aside>

    <section class="workspace">
      <header class="topbar">
        <div>
          <span class="eyebrow">管理控制台</span>
          <h1>{{ title }}</h1>
        </div>
        <div class="topbar-state">
          <button class="button secondary announcement-button" type="button" @click="openAnnouncement">公告</button>
          <button class="icon-button background-button" type="button" popovertarget="background-settings" title="自定义背景" aria-label="自定义背景"><ImagePlus :size="17" /></button>
          <div id="background-settings" class="background-popover" popover="auto">
            <strong>背景</strong>
            <p>选择一张图片，透过玻璃看见你的风景。</p>
            <input ref="backgroundInput" type="file" accept="image/*" aria-label="选择背景图片" hidden @change="chooseBackground" />
            <button class="button secondary" type="button" :disabled="backgroundBusy" @click="backgroundInput?.click()"><ImagePlus :size="16" />{{ backgroundBusy ? '正在处理图片…' : background ? '更换图片' : '选择图片' }}</button>
            <button class="button secondary" type="button" :disabled="!background || backgroundBusy" @click="resetBackground">恢复极光背景</button>
            <label class="toggle-field">
              <input v-model="lowPower" type="checkbox" aria-label="低性能模式" @change="saveLowPower" />
              <span class="toggle-control" />
              <span><strong>低性能模式</strong><small>暂停极光动画，关闭毛玻璃模糊</small></span>
            </label>
            <p v-if="backgroundError" class="background-error" role="alert">{{ backgroundError }}</p>
          </div>
          <label class="theme-stage-control transparency-control" :title="`玻璃透明度：${transparency}%`">
            <div class="theme-stage-track">
              <span class="theme-stage-line" aria-hidden="true" />
              <input class="theme-stage-slider" type="range" min="0" max="100" step="10" :value="transparency" aria-label="玻璃透明度" :aria-valuetext="`${transparency}% 透明`" @input="updateTransparency" />
            </div>
            <span class="transparency-value">{{ transparency }}%</span>
          </label>
          <div class="theme-stage-control" title="切换控制台主题色">
            <span class="visually-hidden">主题色：{{ currentTheme.name }}</span>
            <div class="theme-stage-track">
              <span class="theme-stage-line" aria-hidden="true" />
              <span class="theme-stage-dots" aria-hidden="true">
                <i v-for="(stage, index) in themeStages" :key="stage.name" :style="{ '--stage-left': `${index * 100 / (themeStages.length - 1)}%`, '--stage-color': index === 7 ? 'var(--stage-ink)' : stage.accent }" />
              </span>
              <input
                class="theme-stage-slider"
                type="range"
                min="0"
                :max="themeStages.length - 1"
                step="1"
                :value="themeStage"
                :aria-label="`主题色：${currentTheme.name}`"
                :title="`主题色：${currentTheme.name}`"
                @input="updateTheme"
              />
            </div>
          </div>
          <button class="icon-button mode-toggle" type="button" :title="lightMode ? '切换为深色' : '切换为亮色'" :aria-label="lightMode ? '切换为深色' : '切换为亮色'" :aria-pressed="lightMode" @click="toggleMode">
            <Moon v-if="lightMode" :size="17" /><Sun v-else :size="17" />
          </button>
          <span :class="['connection-state', { online }]">
            <i />{{ online ? '已连接' : '未连接' }}
          </span>
          <span class="admin-session"><UserRound :size="15" /><span>{{ auth.username }}</span></span>
          <button class="icon-button" type="button" title="退出登录" aria-label="退出登录" :disabled="loggingOut" @click="logout"><LogOut :size="16" /></button>
        </div>
      </header>
      <main class="main-content">
        <RouterView />
      </main>
    </section>

  </div>
  <BaiBaiBookHost v-if="auth?.authenticated" />
  <dialog ref="announcementDialog" class="announcement-dialog" aria-labelledby="announcement-title">
    <h2 id="announcement-title">公告</h2>
    <div class="announcement-timeline">
      <article class="announcement-entry">
        <div class="announcement-content">
          <time datetime="2026-12-22">2026.12.22</time>
          <p>新推出AI网页反代工具《Tokibble》，可搭配《一只猫娘》使用，项目地址：<a href="https://github.com/MoEternal/Tokibble" target="_blank" rel="noopener noreferrer">https://github.com/MoEternal/Tokibble</a></p>
        </div>
      </article>
      <article class="announcement-entry">
        <div class="announcement-content">
          <time datetime="2026-09-30">2026.9.30</time>
          <p>微信使用 <a href="https://github.com/wechatferry/wechatferry" target="_blank" rel="noopener noreferrer">WeChatFerry</a> 连接本程序，目前处于测试阶段，不保证稳定性。</p>
        </div>
      </article>
    </div>
    <p v-if="announcementError" role="alert">{{ announcementError }}</p>
    <div class="announcement-actions">
      <button class="button secondary" type="button" @click="dismissAnnouncement">不再弹出</button>
      <button class="button primary" type="button" autofocus @click="announcementDialog?.close()">关闭</button>
    </div>
    <p class="announcement-feedback" style="text-align: center; margin-bottom: 0">任何问题、建议和兼容性反馈可以提交至 <a href="https://github.com/MoEternal/A-Cat-Girl/issues" target="_blank" rel="noopener noreferrer">Issues</a> 或在 Discord @楼主</p>
  </dialog>
</template>

<style>
.ambient-background.low-power::before, .ambient-background.low-power::after { animation: none; }
#app:has(> .low-power) { --glass-filter: none; --glass-bg-strong: var(--surface-strong); }
#app:has(> .low-power) :is(.background-popover, .account-platform-menu, .baibai-host-backdrop),
#app:has(> .low-power) .announcement-dialog::backdrop { backdrop-filter: none; }
.background-popover .toggle-field:focus-within { outline: 2px solid var(--accent); }
</style>
