const PLUGIN_ID = 'baibai_book'
const ACTION_ROOT = `/api/plugins/${PLUGIN_ID}/admin-actions`
const nativeFetch = window.fetch.bind(window)

let snapshot = null
let signature = ''
let memoryRevision = ''
let polling = false
let writeRevision = 0
let pendingWrites = 0
let saveSettingsTimer = 0
let saveMetadataTimer = 0
let busyUntil = 0
const handledGates = new Set()
const pendingPromptWrites = new Set()

async function action(name, payload = {}) {
  const saving = ['save-chat', 'save-metadata', 'set-prompt'].includes(name)
  if (saving) {
    const memoryId = snapshot?.memory_binding?.selected_memory_id
    if (!memoryId) return { saved: false, changed: false }
    payload.memory_id = memoryId
    writeRevision++
    pendingWrites++
  }
  const response = await nativeFetch(`${ACTION_ROOT}/${encodeURIComponent(name)}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ payload }),
  }).finally(() => {
    if (saving) pendingWrites--
  })
  const data = await response.json().catch(() => ({}))
  if (!response.ok) throw new Error(data.detail || `柏宝书桥接请求失败 (${response.status})`)
  return data.result
}

class EventBus {
  handlers = new Map()

  on(name, handler) {
    const handlers = this.handlers.get(name) || new Set()
    handlers.add(handler)
    this.handlers.set(name, handlers)
  }

  off(name, handler) {
    this.handlers.get(name)?.delete(handler)
  }

  async emit(name, ...args) {
    for (const handler of [...(this.handlers.get(name) || [])]) {
      try {
        await handler(...args)
      } catch (error) {
        console.error(`[柏宝书] 事件 ${name} 执行失败`, error)
      }
    }
  }
}

const eventTypes = {
  USER_MESSAGE_RENDERED: 'USER_MESSAGE_RENDERED',
  CHARACTER_MESSAGE_RENDERED: 'CHARACTER_MESSAGE_RENDERED',
  MESSAGE_SENT: 'MESSAGE_SENT',
  GENERATION_STARTED: 'GENERATION_STARTED',
  GENERATION_ENDED: 'GENERATION_ENDED',
  MESSAGE_SWIPED: 'MESSAGE_SWIPED',
  MESSAGE_DELETED: 'MESSAGE_DELETED',
  MESSAGE_EDITED: 'MESSAGE_EDITED',
  MESSAGE_UPDATED: 'MESSAGE_UPDATED',
  CHAT_CHANGED: 'CHAT_CHANGED',
}

const eventSource = new EventBus()

const context = {
  chat: [],
  chatMetadata: {},
  extensionSettings: {},
  name1: '用户',
  name2: '当前角色',
  characters: [],
  characterId: undefined,
  groupId: undefined,
  maxContext: 131072,
  eventSource,
  eventTypes,
  event_types: eventTypes,
  _conversationId: '',
  _worldBooks: [],

  getCurrentChatId() {
    return this._conversationId || undefined
  },

  getRequestHeaders() {
    return { 'Content-Type': 'application/json' }
  },

  saveSettingsDebounced() {
    clearTimeout(saveSettingsTimer)
    notifyHostPrefs()
    saveSettingsTimer = window.setTimeout(() => {
      void action('save-settings', { extension_settings: context.extensionSettings }).catch(reportError)
    }, 350)
  },

  saveMetadataDebounced() {
    clearTimeout(saveMetadataTimer)
    saveMetadataTimer = window.setTimeout(() => void context.saveMetadata().catch(reportError), 350)
  },

  async saveMetadata() {
    if (!context._conversationId) return
    busyUntil = Date.now() + 750
    await action('save-metadata', {
      conversation_id: context._conversationId,
      chat_metadata: context.chatMetadata,
    })
  },

  async saveChat() {
    if (!context._conversationId) return
    busyUntil = Date.now() + 1000
    const result = await action('save-chat', {
      conversation_id: context._conversationId,
      messages: context.chat.map(message => ({
        id: message.__catgirl_id || '',
        is_user: Boolean(message.is_user),
        is_system: Boolean(message.is_system),
        mes: String(message.mes || ''),
        extra: message.extra || {},
      })),
    })
    const ids = Array.isArray(result?.message_ids) ? result.message_ids : []
    for (let index = 0; index < ids.length && index < context.chat.length; index += 1) {
      context.chat[index].__catgirl_id = ids[index]
    }
  },

  async reloadCurrentChat() {
    if (!context._conversationId) return
    const data = await action('sync', { conversation_id: context._conversationId })
    await applySnapshot(data, true)
  },

  async generateRaw(params = {}) {
    if (!context._conversationId) throw new Error('当前没有聊天记录')
    const prompt = Array.isArray(params.prompt)
      ? params.prompt
      : [{ role: 'user', content: String(params.prompt || '') }]
    busyUntil = Date.now() + 1500
    const result = await action('generate', {
      conversation_id: context._conversationId,
      messages: prompt,
      max_tokens: params.responseLength || 65535,
      temperature: 1,
    })
    return String(result?.content || '')
  },

  ConnectionManagerRequestService: {
    async sendRequest(_profileId, prompt, maxTokens, _custom, overridePayload = {}) {
      const content = await context.generateRaw({
        prompt,
        responseLength: maxTokens,
        temperature: overridePayload.temperature,
      })
      return { content }
    },
  },

  setExtensionPrompt(key, content, position, depth, _scan, role) {
    if (!context._conversationId) return
    busyUntil = Date.now() + 500
    const write = action('set-prompt', {
      conversation_id: context._conversationId,
      key,
      content,
      position,
      depth,
      role,
    }).catch(reportError)
    trackPromptWrite(write)
  },

  async executeSlashCommandsWithOptions(command) {
    if (!context._conversationId) return null
    const result = await action('slash', {
      conversation_id: context._conversationId,
      command,
    })
    await context.reloadCurrentChat()
    return result
  },

  substituteParams(content) {
    return String(content || '')
      .replaceAll('{{user}}', context.name1)
      .replaceAll('{{char}}', context.name2)
      .replaceAll('<user>', context.name1)
      .replaceAll('<USER>', context.name1)
      .replaceAll('<char>', context.name2)
      .replaceAll('<BOT>', context.name2)
  },

  getWorldInfoNames() {
    return context._worldBooks.map(book => book.name)
  },

  async getWorldInfoPrompt(chat) {
    const entries = activateWorldEntries(chat)
    const before = []
    const after = []
    const depth = []
    for (const entry of entries) {
      if (entry.position === 1) after.push(entry.content)
      else if (entry.position === 4) {
        depth.push({
          depth: entry.insertion_depth || 4,
          role: roleNumber(entry.role),
          entries: [entry.content],
        })
      } else before.push(entry.content)
    }
    return {
      worldInfoBefore: before.join('\n\n'),
      worldInfoAfter: after.join('\n\n'),
      worldInfoString: [...before, ...after].join('\n\n'),
      worldInfoDepth: depth,
      anBefore: [],
      anAfter: [],
    }
  },
}

function roleNumber(role) {
  if (role === 'user') return 1
  if (role === 'assistant') return 2
  return 0
}

function activateWorldEntries(chat) {
  const haystack = (Array.isArray(chat) ? chat : [chat]).join('\n').toLowerCase()
  const result = []
  for (const book of context._worldBooks) {
    for (const entry of book.entries || []) {
      if (!entry.enabled || !entry.content) continue
      const primary = (entry.primary_keys || []).filter(Boolean)
      const secondary = (entry.secondary_keys || []).filter(Boolean)
      const primaryHit = primary.some(key => haystack.includes(String(key).toLowerCase()))
      let active = entry.constant || primaryHit
      if (active && entry.selective && secondary.length) {
        const hits = secondary.map(key => haystack.includes(String(key).toLowerCase()))
        if (entry.selective_logic === 1) active = hits.every(Boolean)
        else if (entry.selective_logic === 2) active = !hits.some(Boolean)
        else if (entry.selective_logic === 3) active = !hits.every(Boolean)
        else active = hits.some(Boolean)
      }
      if (active) result.push({ ...entry, world: book.name })
    }
  }
  return result.sort((left, right) => (left.insertion_order || 0) - (right.insertion_order || 0))
}

function toMessage(item) {
  const isUser = item.role === 'user'
  return {
    __catgirl_id: item.id,
    name: isUser ? context.name1 : context.name2,
    is_user: isUser,
    is_system: Boolean(item.is_system),
    mes: String(item.content || ''),
    swipes: [String(item.content || '')],
    swipe_id: 0,
    send_date: item.created_at,
    extra: structuredClone(item.extra || {}),
  }
}

async function applySnapshot(data, emitEvents) {
  snapshot = data
  const previousId = context._conversationId
  const previousMemoryRevision = memoryRevision
  const previousMessages = new Map(context.chat.map(message => [message.__catgirl_id, message]))
  const previousIds = new Set(previousMessages.keys())
  const changedIds = new Set()
  const editedIds = new Set()
  const selected = data?.conversation

  context._conversationId = selected?.id || ''
  context.name1 = data?.user_name || '用户'
  context.name2 = data?.character_name || '当前角色'
  context.characters = Array.isArray(data?.characters) ? data.characters : []
  context.characterId = data?.character_id ?? undefined
  context.groupId = selected?.external_id?.includes(':group:') ? selected.external_id : undefined
  context.maxContext = data?.max_context || 131072
  context._worldBooks = Array.isArray(data?.world_books) ? data.world_books : []

  replaceObject(context.extensionSettings, data?.extension_settings || {})
  notifyHostPrefs()
  replaceObject(context.chatMetadata, data?.chat_metadata || {})

  const nextMessages = (data?.messages || []).map(item => {
    const existing = previousMessages.get(item.id)
    const mapped = toMessage(item)
    if (!existing) return mapped
    if (existing.mes !== mapped.mes) editedIds.add(item.id)
    if (
      existing.mes !== mapped.mes
      || existing.is_system !== mapped.is_system
      || JSON.stringify(existing.extra || {}) !== JSON.stringify(mapped.extra || {})
    ) changedIds.add(item.id)
    Object.assign(existing, mapped)
    return existing
  })
  const nextIds = new Set(nextMessages.map(message => message.__catgirl_id))
  const hasDeletedMessages = previousId === context._conversationId
    && [...previousIds].some(messageId => !nextIds.has(messageId))
  context.chat.splice(0, context.chat.length, ...nextMessages)
  signature = data?.signature || ''
  memoryRevision = data?.memory_revision || ''
  window.dispatchEvent(new CustomEvent('catgirl:baibai-memory-binding', {
    detail: {
      conversations: structuredClone(data?.conversations || []),
      memory_binding: structuredClone(data?.memory_binding || { memories: [], selected_memory_id: null }),
      conversation_id: context._conversationId,
    },
  }))

  if (!emitEvents) {
    await handleGenerationGate(data?.generation_gate)
    return
  }
  if (previousId !== context._conversationId) {
    await eventSource.emit(eventTypes.CHAT_CHANGED, context._conversationId)
    await handleGenerationGate(data?.generation_gate)
    return
  }
  if (hasDeletedMessages) {
    await eventSource.emit(eventTypes.MESSAGE_DELETED)
  }
  if (previousMemoryRevision !== memoryRevision) {
    await eventSource.emit(eventTypes.CHAT_CHANGED, context._conversationId)
    await handleGenerationGate(data?.generation_gate)
    return
  }
  for (let index = 0; index < context.chat.length; index += 1) {
    const message = context.chat[index]
    if (previousIds.has(message.__catgirl_id)) continue
    if (message.is_user) {
      await eventSource.emit(eventTypes.MESSAGE_SENT, index)
      await eventSource.emit(eventTypes.USER_MESSAGE_RENDERED, index)
    } else {
      await eventSource.emit(eventTypes.CHARACTER_MESSAGE_RENDERED, index)
      await eventSource.emit(eventTypes.GENERATION_ENDED, index)
      // CatGirl 的后端生成结束后消息才进入历史；在这里触发同一条增量摘要管线。
      await eventSource.emit(eventTypes.USER_MESSAGE_RENDERED, index)
    }
  }
  for (let index = 0; index < context.chat.length; index += 1) {
    const message = context.chat[index]
    if (previousIds.has(message.__catgirl_id) && changedIds.has(message.__catgirl_id)) {
      await eventSource.emit(
        editedIds.has(message.__catgirl_id) ? eventTypes.MESSAGE_EDITED : eventTypes.MESSAGE_UPDATED,
        index,
      )
    }
  }
  await handleGenerationGate(data?.generation_gate)
}

function replaceObject(target, source) {
  for (const key of Object.keys(target)) delete target[key]
  Object.assign(target, structuredClone(source))
}

function notifyHostPrefs() {
  const prefs = context.extensionSettings?.baibai_book?.ui || {}
  window.parent.postMessage({ type: 'catgirl:baibai-prefs', prefs: structuredClone(prefs) }, location.origin)
}

function trackPromptWrite(promise) {
  pendingPromptWrites.add(promise)
  void promise.finally(() => pendingPromptWrites.delete(promise))
}

async function handleGenerationGate(gate) {
  if (!gate || gate.status !== 'pending' || !gate.id || handledGates.has(gate.id)) return
  const runtime = window.__CATGIRL_BAIBAI_RUNTIME__
  if (typeof runtime?.handleGenerationGate !== 'function' || !context._conversationId) return
  handledGates.add(gate.id)
  const gateId = String(gate.id)
  try {
    const claim = await action('claim-gate', {
      conversation_id: context._conversationId,
      gate_id: gateId,
    })
    if (!claim?.claimed) return
    const result = await runtime.handleGenerationGate()
    // 上游在内存中落叶和刷新提示槽；闸门放行前强制把这些变化全部写到后台。
    await context.saveChat()
    await context.saveMetadata()
    await Promise.all([...pendingPromptWrites])
    await action('resolve-gate', {
      conversation_id: context._conversationId,
      gate_id: gateId,
      aborted: result?.aborted === true,
      error: '',
    })
  } catch (error) {
    await action('resolve-gate', {
      conversation_id: context._conversationId,
      gate_id: gateId,
      aborted: true,
      error: error instanceof Error ? error.message : String(error),
    }).catch(reportError)
  }
}

async function poll() {
  if (polling || pendingWrites || Date.now() < busyUntil) return
  const revision = writeRevision
  const previous = snapshot
  polling = true
  try {
    // 不锁死在旧记录：QQ 的其它会话有新消息时，跟随最近更新的当前记录切换。
    const data = await action('sync')
    if (previous !== snapshot || revision !== writeRevision || Date.now() < busyUntil) return
    if (data?.signature !== signature) await applySnapshot(data, true)
    else await handleGenerationGate(data?.generation_gate)
  } catch (error) {
    console.error('[柏宝书] 同步失败', error)
  } finally {
    polling = false
  }
}

function reportError(error) {
  console.error('[柏宝书]', error)
  window.toastr?.error?.(error instanceof Error ? error.message : String(error), '柏宝书')
}

function installToasts() {
  const stack = document.createElement('div')
  stack.style.cssText = 'position:fixed;right:18px;bottom:18px;z-index:2147483647;display:grid;gap:8px;max-width:min(360px,calc(100vw - 36px));pointer-events:none'
  document.body.appendChild(stack)
  const show = (message, type = 'info') => {
    const item = document.createElement('div')
    const colors = { success: '#287d55', error: '#b43838', warning: '#9b681c', info: '#365f8d' }
    item.textContent = String(message || '')
    item.style.cssText = `padding:10px 13px;border-radius:6px;background:${colors[type]};color:white;font:13px/1.5 system-ui;box-shadow:0 8px 24px #0005`
    stack.appendChild(item)
    setTimeout(() => item.remove(), 3500)
  }
  window.toastr = {
    success: message => show(message, 'success'),
    error: message => show(message, 'error'),
    warning: message => show(message, 'warning'),
    info: message => show(message, 'info'),
  }
}

function installJqueryCompatibility() {
  window.$ = input => {
    if (typeof input === 'function') {
      if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', input, { once: true })
      else queueMicrotask(input)
      return undefined
    }
    return {
      length: 0,
      on() { return this },
      off() { return this },
      append() { return this },
      prepend() { return this },
      hide() { return this },
      remove() { return this },
      attr() { return undefined },
      find() { return this },
    }
  }
  window.jQuery = window.$
}

function decodeProxyBody(result) {
  if (!result?.base64) return String(result?.body || '')
  const binary = atob(String(result.body || ''))
  const bytes = Uint8Array.from(binary, character => character.charCodeAt(0))
  return bytes
}

function proxyResponse(result) {
  return new Response(decodeProxyBody(result), {
    status: result?.status || 500,
    headers: result?.headers || { 'Content-Type': 'text/plain' },
  })
}

async function proxyExternal(url, init = {}) {
  const headers = Object.fromEntries(new Headers(init.headers || {}).entries())
  const result = await action('proxy-fetch', {
    url,
    method: init.method || 'GET',
    headers,
    body: typeof init.body === 'string' ? init.body : undefined,
    timeout: 180,
  })
  return proxyResponse(result)
}

function completionEndpoint(base) {
  const clean = String(base || '').replace(/\/+$/, '')
  return /\/chat\/completions$/i.test(clean) ? clean : `${clean}/chat/completions`
}

async function proxyChatCompletion(init = {}) {
  const body = JSON.parse(String(init.body || '{}'))
  const stream = Boolean(body.stream)
  const custom = body.chat_completion_source === 'custom'
  const target = completionEndpoint(custom ? body.custom_url : body.reverse_proxy)
  const headers = custom
    ? JSON.parse(String(body.custom_include_headers || '{}'))
    : { Authorization: `Bearer ${String(body.proxy_password || '')}` }
  const extraBody = custom ? JSON.parse(String(body.custom_include_body || '{}')) : {}
  delete body.chat_completion_source
  delete body.reverse_proxy
  delete body.proxy_password
  delete body.custom_url
  delete body.custom_include_headers
  delete body.custom_include_body
  Object.assign(body, extraBody)
  body.stream = false
  const response = await proxyExternal(target, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...headers },
    body: JSON.stringify(body),
  })
  if (!stream || !response.ok) return response
  const data = await response.json()
  const content = data?.choices?.[0]?.message?.content ?? data?.choices?.[0]?.text ?? ''
  const sse = `data: ${JSON.stringify({ choices: [{ delta: { content } }] })}\n\ndata: [DONE]\n\n`
  return new Response(sse, { status: 200, headers: { 'Content-Type': 'text/event-stream' } })
}

async function proxyModels(init = {}) {
  const body = JSON.parse(String(init.body || '{}'))
  const target = `${String(body.reverse_proxy || '').replace(/\/+$/, '')}/models`
  return proxyExternal(target, {
    method: 'GET',
    headers: { Authorization: `Bearer ${String(body.proxy_password || '')}` },
  })
}

async function vectorRequest(url, init = {}) {
  if (url.pathname.endsWith('/status')) {
    const data = await action('vector', { operation: 'status' })
    return Response.json({ ok: true, data })
  }
  const operation = url.pathname.split('/v1/')[1]
  const body = JSON.parse(String(init.body || '{}'))
  const data = await action('vector', { operation, ...body })
  return Response.json({ ok: true, data })
}

window.fetch = async (input, init = {}) => {
  const requestUrl = typeof input === 'string' || input instanceof URL ? String(input) : input.url
  const url = new URL(requestUrl, location.href)
  if (url.origin === location.origin) {
    if (url.pathname === '/api/backends/chat-completions/generate') return proxyChatCompletion(init)
    if (url.pathname === '/api/backends/chat-completions/status') return proxyModels(init)
    if (url.pathname.startsWith('/api/plugins/baibaoku/v1/')) return vectorRequest(url, init)
    if (url.pathname === '/api/images/upload') {
      const body = JSON.parse(String(init.body || '{}'))
      const data = await action('image-upload', body)
      return Response.json(data)
    }
    if (url.pathname === '/api/extensions/update') {
      return Response.json({ error: '请随应用更新柏宝书' }, { status: 409 })
    }
    return nativeFetch(input, init)
  }
  if (url.protocol === 'http:' || url.protocol === 'https:') return proxyExternal(url.href, init)
  return nativeFetch(input, init)
}

window.SillyTavern = { getContext: () => context }
window.__CATGIRL_BAIBAI_HOST__ = true
window.__CATGIRL_BAIBAI__ = {
  getMemoryBindingState() {
    return {
      conversations: structuredClone(snapshot?.conversations || []),
      memory_binding: structuredClone(snapshot?.memory_binding || { memories: [], selected_memory_id: null }),
      conversation_id: context._conversationId,
    }
  },
  async switchConversation(conversationId) {
    const data = await action('sync', { conversation_id: String(conversationId || '') })
    await applySnapshot(data, true)
    return this.getMemoryBindingState()
  },
  async selectCharacter(characterId) {
    const data = await action('select-character', {
      conversation_id: context._conversationId,
      character_id: String(characterId || ''),
    })
    await applySnapshot(data, true)
    return this.getMemoryBindingState()
  },
  async bindMemory(memoryId, characterId = '') {
    const data = await action('bind-memory', {
      conversation_id: context._conversationId,
      memory_id: String(memoryId || ''),
      character_id: String(characterId || ''),
    })
    await applySnapshot(data, true)
    return this.getMemoryBindingState()
  },
  async createMemory(characterId = '') {
    const data = await action('create-memory', {
      conversation_id: context._conversationId,
      character_id: String(characterId || ''),
    })
    await applySnapshot(data, true)
    return this.getMemoryBindingState()
  },
  async renameMemory(memoryId, name) {
    const data = await action('rename-memory', {
      conversation_id: context._conversationId,
      memory_id: String(memoryId || ''),
      name: String(name || ''),
    })
    await applySnapshot(data, true)
    return this.getMemoryBindingState()
  },
  async deleteMemory(memoryId) {
    const data = await action('delete-memory', {
      conversation_id: context._conversationId,
      memory_id: String(memoryId || ''),
    })
    await applySnapshot(data, true)
    return this.getMemoryBindingState()
  },
  async getDataTableMemoryImportStatus() {
    return action('memory-import-status')
  },
  async importDataTableMemory(content, fileName = 'dataTable_memory.json') {
    return action('import-datatable-memory', {
      content: String(content || ''),
      file_name: String(fileName || 'dataTable_memory.json'),
    })
  },
  async cancelDataTableMemoryImport() {
    return action('cancel-datatable-memory')
  },
  async doNewChat() {
    const data = await action('new-chat', { conversation_id: context._conversationId })
    await applySnapshot(data, true)
  },
  async checkWorldInfo(chat) {
    return { allActivatedEntries: new Set(activateWorldEntries(chat)) }
  },
  appendChatInput(text) {
    window.parent.postMessage({ type: 'catgirl:baibai-input', text: String(text || '') }, location.origin)
    return true
  },
}

installToasts()
installJqueryCompatibility()

try {
  const initial = await action('bootstrap')
  await applySnapshot(initial, false)
  await import(`./index.js${new URL(import.meta.url).search}`)
  await handleGenerationGate(snapshot?.generation_gate)
  window.parent.postMessage({ type: 'catgirl:baibai-ready' }, location.origin)
  window.setInterval(() => void poll(), 300)
} catch (error) {
  reportError(error)
  document.body.innerHTML = `<div style="padding:24px;color:#fff;background:#321;font:14px/1.6 system-ui">柏宝书加载失败：${String(error?.message || error)}</div>`
}
