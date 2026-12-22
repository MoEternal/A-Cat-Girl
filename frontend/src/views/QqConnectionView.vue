<script setup lang="ts">
import { computed, onMounted, onUnmounted, reactive, ref } from 'vue'
import {
  Check,
  ChevronDown,
  CircleAlert,
  Copy,
  KeyRound,
  Link,
  Radio,
  RefreshCw,
  Save,
  ShieldAlert,
  Wifi,
  WifiOff,
} from '@lucide/vue'

import { api, json } from '../api'
import type { OneBotConfig, OneBotStatus, WeChatConfig, WeChatStatus } from '../types'

const config = ref<OneBotConfig | null>(null)
const platform = ref<'qq' | 'wechat'>('qq')
const platformMenu = ref<HTMLElement | null>(null)
const platformButton = ref<HTMLButtonElement | null>(null)
const platformMenuOpen = ref(false)
const wechatStatus = ref<WeChatStatus | null>(null)
const wechatForm = reactive({
  enabled: false, host: '127.0.0.1', port: 10086,
  private_messages: true, group_messages: false,
  super_admin_ids: '', faults_admin_only: false,
  private_allowlist: '', group_allowlist: '', api_timeout_seconds: 15,
})
const status = ref<OneBotStatus | null>(null)
const loading = ref(true)
const saving = ref(false)
const error = ref('')
const notice = ref('')
let statusTimer: number | undefined

const form = reactive({
  enabled: false,
  connection_mode: 'reverse' as 'reverse' | 'forward',
  reverse_ws_url: '',
  forward_ws_url: '',
  access_token: '',
  private_messages: true,
  group_messages: false,
  super_admin_ids: '',
  faults_admin_only: false,
  private_allowlist: '',
  group_allowlist: '',
  api_timeout_seconds: 60,
})

const defaultReverseUrl = computed(() => {
  const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
  return `${protocol}//${window.location.host}/onebot/v11/ws`
})

const connectionModeLabel = computed(() => form.connection_mode === 'forward' ? '正向 WebSocket' : '反向 WebSocket')

function parseIds(value: string): string[] {
  return value.split(/[\s,，]+/).map((item) => item.trim()).filter(Boolean)
}

function applyConfig(value: OneBotConfig) {
  config.value = value
  Object.assign(form, {
    enabled: value.enabled,
    connection_mode: value.connection_mode ?? 'reverse',
    reverse_ws_url: value.reverse_ws_url || defaultReverseUrl.value,
    forward_ws_url: value.forward_ws_url ?? '',
    access_token: '',
    private_messages: value.private_messages,
    group_messages: value.group_messages,
    super_admin_ids: value.super_admin_ids.join(';'),
    faults_admin_only: value.faults_admin_only,
    private_allowlist: value.private_allowlist.join('\n'),
    group_allowlist: value.group_allowlist.join('\n'),
    api_timeout_seconds: value.api_timeout_seconds,
  })
}

function selectPlatform(value: 'qq' | 'wechat') {
  platformMenu.value?.hidePopover()
  platformButton.value?.focus()
  if (platform.value === value) return
  platform.value = value
  void load()
}

function togglePlatformMenu(event: Event) {
  platformMenuOpen.value = (event as ToggleEvent).newState === 'open'
  if (platformMenuOpen.value) platformMenu.value?.querySelector<HTMLButtonElement>('[aria-checked="true"]')?.focus()
}

function navigatePlatformMenu(event: KeyboardEvent) {
  if (!['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) return
  event.preventDefault()
  const options = Array.from(platformMenu.value?.querySelectorAll<HTMLButtonElement>('button') ?? [])
  const current = options.indexOf(document.activeElement as HTMLButtonElement)
  const next = event.key === 'Home' ? 0 : event.key === 'End' ? options.length - 1 : (current + (event.key === 'ArrowDown' ? 1 : -1) + options.length) % options.length
  options[next]?.focus()
}

async function load() {
  loading.value = true
  error.value = ''
  notice.value = ''
  try {
    if (platform.value === 'wechat') {
      const [loadedConfig, loadedStatus] = await Promise.all([
        api<WeChatConfig>('/api/wechat/config'), api<WeChatStatus>('/api/wechat/status'),
      ])
      Object.assign(wechatForm, loadedConfig, {
        super_admin_ids: (loadedConfig.super_admin_ids ?? []).join(';'),
        private_allowlist: loadedConfig.private_allowlist.join('\n'),
        group_allowlist: loadedConfig.group_allowlist.join('\n'),
      })
      wechatStatus.value = loadedStatus
      return
    }
    const [loadedConfig, loadedStatus] = await Promise.all([
      api<OneBotConfig>('/api/onebot/config'),
      api<OneBotStatus>('/api/onebot/status'),
    ])
    applyConfig(loadedConfig)
    status.value = loadedStatus
  } catch (reason) {
    error.value = reason instanceof Error ? reason.message : '账号接入配置加载失败'
  } finally {
    loading.value = false
  }
}

async function refreshStatus() {
  const selected = platform.value
  try {
    if (selected === 'wechat') {
      wechatStatus.value = await api<WeChatStatus>('/api/wechat/status')
      return
    }
    status.value = await api<OneBotStatus>('/api/onebot/status')
  } catch {
    if (selected === 'wechat') wechatStatus.value = null
    else status.value = null
  }
}

async function save() {
  saving.value = true
  error.value = ''
  notice.value = ''
  try {
    const current = platform.value === 'wechat' ? wechatForm : form
    const admins = [...new Set(current.super_admin_ids.split(/[;；]/).map(id => id.trim()).filter(Boolean))]
    if (current.faults_admin_only && !admins.length) throw new Error('请至少填写一个超级管理员ID')
    if (platform.value === 'wechat') {
      if (admins.some(id => !/^[A-Za-z0-9_.-]{1,128}$/.test(id))) throw new Error('请填写个人微信号或 wxid')
      await api<WeChatConfig>('/api/wechat/config', json('PUT', {
        ...wechatForm,
        super_admin_ids: admins,
        private_allowlist: parseIds(wechatForm.private_allowlist),
        group_allowlist: parseIds(wechatForm.group_allowlist),
      }))
      await refreshStatus()
      wechatForm.super_admin_ids = admins.join(';')
      notice.value = '微信接入配置已保存'
      return
    }
    if (admins.some(id => !/^\d{1,40}$/.test(id))) throw new Error('超级管理员 QQ 号只能包含数字')
    const payload: Record<string, unknown> = {
      enabled: form.enabled,
      super_admin_ids: admins,
      faults_admin_only: form.faults_admin_only,
      connection_mode: form.connection_mode,
      reverse_ws_url: form.reverse_ws_url,
      forward_ws_url: form.forward_ws_url,
      private_messages: form.private_messages,
      group_messages: form.group_messages,
      private_allowlist: parseIds(form.private_allowlist),
      group_allowlist: parseIds(form.group_allowlist),
      api_timeout_seconds: form.api_timeout_seconds,
    }
    if (form.access_token) payload.access_token = form.access_token
    const updated = await api<OneBotConfig>('/api/onebot/config', json('PUT', payload))
    applyConfig(updated)
    await refreshStatus()
    notice.value = 'QQ 接入配置已保存'
  } catch (reason) {
    error.value = reason instanceof Error ? reason.message : '保存失败'
  } finally {
    saving.value = false
  }
}

async function copyUrl() {
  try {
    await navigator.clipboard.writeText(form.reverse_ws_url.trim() || defaultReverseUrl.value)
    notice.value = '反向 WebSocket 地址已复制'
  } catch {
    error.value = '浏览器未允许复制，请手动选择地址'
  }
}

onMounted(async () => {
  await load()
  statusTimer = window.setInterval(refreshStatus, 5000)
})

onUnmounted(() => {
  if (statusTimer !== undefined) window.clearInterval(statusTimer)
})
</script>

<template>
  <div class="page-stack qq-page">
    <div class="section-heading" style="display: block;">
      <div class="field">
        <span>账号类型</span>
        <div style="display: flex; align-items: center; flex-wrap: wrap; gap: 16px;">
        <button ref="platformButton" class="button secondary account-platform-button" type="button" :disabled="saving || loading" popovertarget="account-platform-menu" aria-haspopup="menu" aria-controls="account-platform-menu" :aria-expanded="platformMenuOpen" :aria-label="`账号类型：${platform === 'qq' ? 'QQ' : '微信（测试）'}`" @keydown.down.prevent="platformMenu?.showPopover()">
          {{ platform === 'qq' ? 'QQ' : '微信（测试）' }}<ChevronDown :size="15" aria-hidden="true" />
        </button>
        <div id="account-platform-menu" ref="platformMenu" class="account-platform-menu" popover="auto" role="menu" aria-label="账号类型" @toggle="togglePlatformMenu" @keydown="navigatePlatformMenu">
          <button type="button" role="menuitemradio" :aria-checked="platform === 'qq'" @click="selectPlatform('qq')">QQ<Check v-if="platform === 'qq'" :size="15" aria-hidden="true" /></button>
          <button type="button" role="menuitemradio" :aria-checked="platform === 'wechat'" @click="selectPlatform('wechat')">微信（测试）<Check v-if="platform === 'wechat'" :size="15" aria-hidden="true" /></button>
        </div>
          <p v-if="platform === 'wechat'" style="margin: 0; color: var(--muted); font-size: 13px;">先启动 WeChatFerry 并登录微信，再填写连接配置。（微信暂时不支持“群聊管理”插件中的@唤醒）</p>
        </div>
      </div>
    </div>
    <div v-if="error" class="notice error-notice"><CircleAlert :size="18" />{{ error }}</div>
    <div v-if="notice" class="notice success-notice"><Check :size="18" />{{ notice }}</div>

    <section v-if="platform === 'qq'" class="section-band qq-status-section">
      <div class="section-heading">
        <div><span class="eyebrow">ONEBOT 11</span><h2>连接状态</h2></div>
        <button class="icon-button" type="button" title="刷新状态" @click="refreshStatus"><RefreshCw :size="17" /></button>
      </div>
      <div class="qq-status-content">
        <span :class="['qq-connection-mark', { connected: status?.connected }]">
          <Wifi v-if="status?.connected" :size="22" />
          <WifiOff v-else :size="22" />
        </span>
        <div class="qq-status-primary">
          <strong>{{ status?.connected ? 'QQ 已连接' : (form.enabled ? (form.connection_mode === 'forward' ? '正在连接 QQ 客户端' : '等待 QQ 客户端连接') : 'QQ 接入已停用') }}</strong>
          <span>{{ status?.self_ids.length ? `账号 ${status.self_ids.join('、')}` : '暂无在线 QQ 账号' }}</span>
          <span v-if="status?.connection_error" class="danger-text">{{ status.connection_error }}</span>
        </div>
        <div class="qq-status-metrics">
          <span><strong>{{ status?.connections ?? 0 }}</strong>连接</span>
          <span><strong>{{ status?.pending_actions ?? 0 }}</strong>待发送</span>
          <span :class="{ 'danger-text': (status?.failed_actions ?? 0) > 0 }"><strong>{{ status?.failed_actions ?? 0 }}</strong>失败</span>
        </div>
      </div>
    </section>

    <section v-if="platform === 'qq'" class="section-band qq-config-section">
      <div class="section-heading">
        <div><span class="eyebrow">{{ connectionModeLabel.toUpperCase() }}</span><h2>接入配置</h2></div>
        <button class="button primary" type="button" :disabled="saving || loading" @click="save"><Save :size="16" />保存配置</button>
      </div>

      <div class="qq-config-body">
        <div v-if="form.enabled && !config?.access_token_configured" class="plugin-security-note qq-token-warning">
          <ShieldAlert :size="19" />
          <div><strong>当前没有访问令牌</strong><span>任何能访问该地址的客户端都可以尝试建立 OneBot 连接。</span></div>
        </div>

        <div class="form-grid qq-config-grid">
          <div class="segmented-control qq-connection-mode span-2" aria-label="WebSocket 接入模式">
            <button :class="{ active: form.connection_mode === 'reverse' }" type="button" @click="form.connection_mode = 'reverse'"><Radio :size="15" />反向 WS</button>
            <button :class="{ active: form.connection_mode === 'forward' }" type="button" @click="form.connection_mode = 'forward'"><Link :size="15" />正向 WS</button>
          </div>
          <label v-if="form.connection_mode === 'reverse'" class="field span-2">
            <span>反向 WebSocket 监听地址</span>
            <div class="input-with-action"><Radio :size="16" /><input v-model.trim="form.reverse_ws_url" type="url" :placeholder="defaultReverseUrl" /><button class="icon-button" type="button" title="复制地址" @click="copyUrl"><Copy :size="16" /></button></div>
          </label>
          <label v-else class="field span-2">
            <span>正向 WebSocket 地址</span>
            <div class="input-with-icon"><Link :size="16" /><input v-model.trim="form.forward_ws_url" type="url" placeholder="ws://127.0.0.1:3001" /></div>
          </label>
          <label class="field span-2">
            <span>访问令牌 <small v-if="config?.access_token_configured">已保存 {{ config.access_token_masked }}</small></span>
            <div class="input-with-icon"><KeyRound :size="16" /><input v-model="form.access_token" type="password" autocomplete="new-password" placeholder="留空则保持现有令牌" /></div>
          </label>

          <label class="setting-toggle qq-setting-toggle">
            <input v-model="form.enabled" type="checkbox" /><span class="check-control"><Check :size="13" /></span>
            <span><strong>启用 QQ 接入</strong><small>{{ form.connection_mode === 'forward' ? '由控制台主动连接填写的 WebSocket 地址。' : '允许建立反向 WebSocket 连接。' }}</small></span>
          </label>
          <label class="setting-toggle qq-setting-toggle">
            <input v-model="form.private_messages" type="checkbox" /><span class="check-control"><Check :size="13" /></span>
            <span><strong>处理私聊消息</strong><small>私聊文本进入当前组合预设。</small></span>
          </label>
          <label class="setting-toggle qq-setting-toggle">
            <input v-model="form.group_messages" type="checkbox" /><span class="check-control"><Check :size="13" /></span>
            <span><strong>处理群聊消息</strong><small>当前会响应允许群中的全部文本消息。</small></span>
          </label>
          <label class="field">
            <span>OneBot 调用超时（秒）</span>
            <input v-model.number="form.api_timeout_seconds" type="number" min="3" max="120" />
          </label>
          <label class="field">
            <span>超级管理员ID <small>（QQ/微信号，分号可填入多个）</small></span>
            <input v-model.trim="form.super_admin_ids" placeholder="QQ 号，用分号分隔" />
          </label>
          <label class="setting-toggle qq-setting-toggle">
            <input v-model="form.faults_admin_only" type="checkbox" /><span class="check-control"><Check :size="13" /></span>
            <span><strong>故障消息仅私聊发送至超级管理员</strong><small>包括 API 报错、故障转移和柏宝书拦截提示。</small></span>
          </label>
          <label class="field">
            <span>私聊允许名单 <small>留空表示全部</small></span>
            <textarea v-model="form.private_allowlist" rows="6" placeholder="每行一个 QQ 号" />
          </label>
          <label class="field">
            <span>群聊允许名单 <small>留空表示全部</small></span>
            <textarea v-model="form.group_allowlist" rows="6" placeholder="每行一个群号" />
          </label>
        </div>
      </div>
    </section>
    <section v-if="platform === 'wechat'" class="section-band qq-status-section">
      <div class="section-heading">
        <div><span class="eyebrow">WECHATFERRY</span><h2>连接状态</h2></div>
        <button class="icon-button" type="button" title="刷新状态" @click="refreshStatus"><RefreshCw :size="17" /></button>
      </div>
      <div class="qq-status-content">
        <span :class="['qq-connection-mark', { connected: wechatStatus?.connected }]"><Wifi v-if="wechatStatus?.connected" :size="22" /><WifiOff v-else :size="22" /></span>
        <div class="qq-status-primary">
          <strong>{{ wechatStatus?.connected ? 'WeChatFerry 已连接' : wechatStatus?.enabled ? '正在连接 WeChatFerry' : '微信接入已停用' }}</strong>
          <span>{{ wechatStatus?.self_id ? `账号 ${wechatStatus.self_id}` : '暂无在线微信账号' }}</span>
          <span v-if="wechatStatus?.connection_error" class="danger-text">{{ wechatStatus.connection_error }}</span>
        </div>
        <div class="qq-status-metrics">
          <span><strong>{{ wechatStatus?.connected ? 1 : 0 }}</strong>连接</span>
          <span><strong>{{ wechatStatus?.pending_actions ?? 0 }}</strong>待发送</span>
          <span :class="{ 'danger-text': (wechatStatus?.failed_actions ?? 0) > 0 }"><strong>{{ wechatStatus?.failed_actions ?? 0 }}</strong>失败</span>
        </div>
      </div>
    </section>
    <section v-if="platform === 'wechat'" class="section-band qq-config-section">
      <div class="section-heading">
        <div><span class="eyebrow">WECHATFERRY RPC</span><h2>接入配置</h2></div>
        <button class="button primary" type="button" :disabled="saving || loading" @click="save"><Save :size="16" />保存配置</button>
      </div>
      <div class="qq-config-body">
        <div class="form-grid qq-config-grid">
          <label class="field"><span>WeChatFerry 主机地址</span><input v-model.trim="wechatForm.host" placeholder="127.0.0.1" /></label>
          <label class="field"><span>RPC 端口</span><input v-model.number="wechatForm.port" type="number" min="1" max="65534" /></label>
          <label class="setting-toggle qq-setting-toggle">
            <input v-model="wechatForm.enabled" type="checkbox" /><span class="check-control"><Check :size="13" /></span>
            <span><strong>启用微信接入</strong><small>保存后连接 WeChatFerry，不影响 QQ 接入。</small></span>
          </label>
          <label class="setting-toggle qq-setting-toggle">
            <input v-model="wechatForm.private_messages" type="checkbox" /><span class="check-control"><Check :size="13" /></span>
            <span><strong>处理私聊消息</strong><small>私聊消息进入当前组合预设。</small></span>
          </label>
          <label class="setting-toggle qq-setting-toggle">
            <input v-model="wechatForm.group_messages" type="checkbox" /><span class="check-control"><Check :size="13" /></span>
            <span><strong>处理群聊消息</strong><small>响应允许群中的全部文本和图片消息。</small></span>
          </label>
          <label class="field"><span>调用超时（秒）</span><input v-model.number="wechatForm.api_timeout_seconds" type="number" min="3" max="120" /></label>
          <label class="field">
            <span>超级管理员ID <small>（QQ/微信号，分号可填入多个）</small></span>
            <input v-model.trim="wechatForm.super_admin_ids" placeholder="微信号或 wxid，用分号分隔" />
          </label>
          <label class="setting-toggle qq-setting-toggle">
            <input v-model="wechatForm.faults_admin_only" type="checkbox" /><span class="check-control"><Check :size="13" /></span>
            <span><strong>故障消息仅私聊发送至超级管理员</strong><small>包括 API 报错、故障转移和柏宝书拦截提示。</small></span>
          </label>
          <label class="field"><span>私聊允许名单 <small>留空表示全部</small></span><textarea v-model="wechatForm.private_allowlist" rows="6" placeholder="每行一个微信 wxid" /></label>
          <label class="field"><span>群聊允许名单 <small>留空表示全部</small></span><textarea v-model="wechatForm.group_allowlist" rows="6" placeholder="每行一个群 ID，如 123456@chatroom" /></label>
        </div>
      </div>
    </section>
  </div>
</template>
