<script setup>
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'

const props = defineProps({ api: { type: Object, default: () => ({}) } })
const ready = ref(false)
const error = ref('')
const notice = ref('')
const modalFeedback = ref(null)
const submittingKey = ref('')
const updateDialog = ref(false)
const updateBusy = ref(false)
const updateInfo = ref(null)
const updateErr = ref('')
async function openUpdate() {
  updateDialog.value = true; updateBusy.value = true; updateErr.value = ''; updateInfo.value = null
  try {
    const r = await props.api.post('plugin/SmartTVPush/update/check', {})
    const d = r?.data || r
    if (d?.success) updateInfo.value = d.data
    else updateErr.value = d?.message || '检查更新失败'
  } catch (e) { updateErr.value = e?.message || '检查更新失败' }
  finally { updateBusy.value = false }
}
async function applyUpdate() {
  updateBusy.value = true; updateErr.value = ''
  try {
    const r = await props.api.post('plugin/SmartTVPush/update/apply', {})
    const d = r?.data || r
    if (d?.success) { message.value = d.message || '更新成功，请重启 MoviePilot 生效'; updateDialog.value = false }
    else updateErr.value = d?.message || '更新失败'
  } catch (e) { updateErr.value = e?.message || '更新失败' }
  finally { updateBusy.value = false }
}
const runtimeVersion = ref('0.3.12')
const active = ref('random')
const busy = ref(false)
const dirty = ref(false)
const state = ref({})
const ptUsage = ref({})
const diskStatus = ref({})
const logs = ref([])
const downloadHistory = ref([])
const activeDownloads = ref([])
const animeCatalog = ref([])
const catalogSource = ref('tmdb')
const catalogPage = ref(1)
const catalogJump = ref(1)
const catalogTotalPages = computed(() => catalogSource.value === 'tmdb' ? (catalogMeta.value.total_pages || 1) : null)
const neighboringPages = computed(() => {
  const end = catalogTotalPages.value ?? (catalogPage.value + (catalogMeta.value.has_next ? 1 : 0))
  return Array.from({ length: Math.max(0, Math.min(end, catalogPage.value + 2) - Math.max(1, catalogPage.value - 2) + 1) }, (_, i) => Math.max(1, catalogPage.value - 2) + i)
})
const catalogMeta = ref({})
const catalogLoading = ref(false)
const catalogError = ref('')
const anilistCards = ref([])
let catalogRequest = 0
let catalogTimer
const catalogUpdatedAt = ref('')
const catalogRefreshing = ref(false)
const catalogActions = ref({})
const catalogFilter = ref('all')
const catalogSearch = ref('')
const catalogFilters = computed(() => [
  { key: 'all', label: '全部' }, ...(catalogSource.value === 'tmdb' ? [{key: 'missing', label: '未入库'}] : []), { key: 'airing', label: '更新中' },
  { key: 'high', label: '高分' }, { key: 'action', label: '动作冒险' },
  { key: 'fantasy', label: '奇幻' }, { key: 'comedy', label: '喜剧' },
  { key: 'ended', label: '已完结' },
])
const historySearch = ref('')
const catalogFilterLabel = computed(() => catalogFilters.value.find(item => item.key === catalogFilter.value)?.label || '全部')
function clearCatalogFilters() { catalogFilter.value = 'all'; catalogSearch.value = ''; goCatalogPage(1) }
const historyPage = ref(1)
const dialog = ref('')
const siteOptions = ref([])
const defaults = () => ({ enabled: false, site_ids: [], disk_guard_enabled: true, disk_guard_path: '/home', disk_stop_gb: 300, disk_resume_gb: 500, telegram_bot_token: '', telegram_token_set: false, telegram_admin_id: '', telegram_channel_id: '',
  random: { enabled: false, mode: 'manual', interval_minutes: 30, batch_size: 5, max_active_downloads: 5, year: 2026 },
  annual: { enabled: false, mode: 'manual', interval_minutes: 30, batch_size: 5, max_active_downloads: 5, year: 2026 },
  anime: { enabled: false, mode: 'manual', interval_minutes: 30, batch_size: 5, max_active_downloads: 5, year: 2026 } })
const config = ref(defaults())
const labels = { random: '随机电视剧', annual: '按年电视剧', anime: '动漫（日/欧美/韩）', missing_tv: '电视剧缺集', missing_anime: '动漫缺集', common: '通用与 Telegram 设置' }
const isLane = computed(() => ['random', 'annual', 'anime'].includes(active.value))
const isMissing = computed(() => active.value.startsWith('missing_'))
const missingItems = ref([])
const missingMeta = ref({})
const missingPage = ref(1)
const missingLoading = ref(false)
async function loadMissing() {
  if (missingLoading.value) return
  missingLoading.value = true
  const tab = active.value
  try {
    const result = await call('missing/page', {kind: tab === 'missing_anime' ? 'anime' : 'tv', page: missingPage.value})
    if (tab !== active.value) return
    if (!result.success) throw new Error(result.message || '读取失败')
    missingItems.value = result.items || []
    missingMeta.value = result
  } catch (e) { error.value = e.message }
  finally { missingLoading.value = false }
}
async function scanMissing() {
  const result = await call('missing/scan')
  notice.value = result.message || ''
  await loadMissing()
}
function missingEpisodes(season) { return (season.missing_numbers || []).map(e => `E${String(e).padStart(2, '0')}`).join('、') }
const lane = computed(() => config.value[active.value] || {})
const detail = computed(() => state.value[active.value] || {})
const candidates = computed(() => detail.value.candidates || [])
const laneLogs = computed(() => logs.value.filter(row => row.type === active.value || (active.value === 'common' && ['Telegram', '设置'].includes(row.type))))
const laneHistory = computed(() => downloadHistory.value.filter(row => row.lane === active.value))
const laneActive = computed(() => activeDownloads.value.filter(row => row.lane === active.value))
const filteredHistory = computed(() => laneHistory.value.filter(row =>
  `${row.title || ''} ${(row.seasons || []).join(' ')} ${row.site_name || ''}`.toLowerCase().includes(historySearch.value.trim().toLowerCase())))
const historyPages = computed(() => Math.max(1, Math.ceil(filteredHistory.value.length / 20)))
const visibleHistory = computed(() => filteredHistory.value.slice((historyPage.value - 1) * 20, historyPage.value * 20))
const visibleAnimeCatalog = computed(() => animeCatalog.value)
watch([catalogSource, catalogFilter, catalogSearch], () => {
  if (catalogSource.value !== 'tmdb' && catalogFilter.value === 'missing') catalogFilter.value = 'all'
  catalogRequest++
  catalogMeta.value = {}
  animeCatalog.value = []
  anilistCards.value = []
  catalogPage.value = 1
  clearTimeout(catalogTimer)
  catalogTimer = setTimeout(loadCatalog, 450)
})
watch(active, value => { if (value === 'anime') loadCatalog(); if (value.startsWith('missing_')) { missingPage.value = 1; loadMissing() } })
watch(catalogUpdatedAt, () => { if (active.value === 'anime' && catalogSource.value === 'tmdb') loadCatalog() })
onUnmounted(() => { clearTimeout(catalogTimer); catalogRequest++ })
async function loadCatalog() {
  const request = ++catalogRequest
  catalogLoading.value = true
  catalogError.value = ''
  const source = catalogSource.value
  try {
    const result = await call('catalog/page', { source, page: catalogPage.value, category: catalogFilter.value, search: catalogSearch.value })
    if (request !== catalogRequest) return
    if (!result.success) { catalogError.value = result.message; return }
    catalogMeta.value = result
    if (source === 'tmdb') animeCatalog.value = result.items || []
    else anilistCards.value = result.items || []
  } catch (e) { if (request === catalogRequest) catalogError.value = '目录读取失败：' + e.message }
  finally { if (request === catalogRequest) catalogLoading.value = false }
}
function goCatalogPage(page) {
  catalogPage.value = Math.max(1, Math.min(Number(page) || 1, catalogTotalPages.value ?? 100))
  catalogJump.value = catalogPage.value
  loadCatalog()
}
function turnCatalogPage(delta) { goCatalogPage(catalogPage.value + delta) }
function seasonButton(show, season) {
  const action = catalogActions.value[`${show.tmdb_id}:${season.label}`]?.status
  if (season.library_state === 'complete') return {text: '已入库', disabled: true, reason: '本季全部集数已入库'}
  if (action === 'searching') return {text: '查找中…', disabled: true}
  if (season.library_state === 'unknown') return {text: '待核对', disabled: true, reason: '等待后台核对 Emby 入库状态'}
  if (season.state === '更新中' || season.library_state === 'partial') return {text: '补缺集', disabled: false, reason: '只下载已播且未入库的单集种子；不会改下整季'}
  if (season.state !== '已播出') return {text: season.state, disabled: true, reason: '尚未播出'}
  return {text: '下载此季', disabled: false, reason: '提交前实时核对 Emby 和下载队列'}
}
function findInTmdb(show) {
  catalogSource.value = 'tmdb'
  catalogFilter.value = 'all'
  catalogSearch.value = show.title.native || show.title.english || show.title.romaji
}
watch([active, historySearch], () => { historyPage.value = 1 })
const seasonText = pack => (pack.seasons || []).map(s => `S${String(s).padStart(2, '0')}${pack.single_only ? ' ' + (pack.episode_numbers?.[s] || []).map(e => `E${String(e).padStart(2, '0')}`).join(',') : ''}`).join(' / ')
const canDownload = (show, index) => config.value[active.value]?.mode === 'manual' && show.status === 'pending' &&
  !(show.submitted_indices || []).includes(index) && !!detail.value.pending?.[show.key]
const unwrap = response => response?.data?.data ?? response?.data ?? response
let timer

async function call(path, body = {}) {
  return unwrap(await props.api.post(`plugin/SmartTVPush/${path}`, body))
}
async function refresh() {
  try {
    const result = await call('status')
    if (!result?.success) { ready.value = false; error.value = result?.message || '读取失败'; return }
    ready.value = true
    runtimeVersion.value = result.version || runtimeVersion.value
    if (!dirty.value) {
      config.value = result.config || defaults()
    }
    siteOptions.value = result.site_options || []
    state.value = result.state || {}
    ptUsage.value = result.pt_usage || {}
    diskStatus.value = result.disk_status || {}
    logs.value = result.logs || []
    downloadHistory.value = result.download_history || []
    activeDownloads.value = result.active_downloads || []
    catalogUpdatedAt.value = result.catalog_updated_at || ''
    catalogRefreshing.value = !!result.catalog_refreshing
    catalogActions.value = result.catalog_actions || {}
    error.value = ''
  } catch (e) { error.value = `读取失败：${e?.message || e}` }
}
async function save() {
  busy.value = true
  try {
    config.value.site_ids = (config.value.site_ids || []).map(Number).filter(Number.isInteger).filter(x => x > 0)
    const result = await call('save', { config: config.value })
    if (!result?.success) { error.value = result?.message || '保存失败'; return }
    config.value = result.config
    dirty.value = false
    notice.value = '设置已保存，定时服务已更新。'
    error.value = ''
  } catch (e) { error.value = `保存失败：${e?.message || e}` }
  finally { busy.value = false }
}
async function run() {
  busy.value = true
  try {
    const result = await call('run', { lane: active.value })
    notice.value = result?.message || ''
    error.value = result?.success ? '' : notice.value
    if (result?.success) setTimeout(refresh, 2000)
  } catch (e) { error.value = `运行失败：${e?.message || e}` }
  finally { busy.value = false }
}
async function checkTelegram() {
  busy.value = true
  try {
    const result = await call('telegram/check')
    notice.value = result?.success ? result.message : ''
    error.value = result?.success ? '' : result?.message || '连接检查失败'
  } catch (e) { error.value = `连接检查失败：${e?.message || e}` }
  finally { busy.value = false }
}
async function checkAniList() {
  busy.value = true
  try {
    const result = await call('anilist/check')
    if (result.success) notice.value = result.message
    else error.value = result.message
  } catch (e) { error.value = 'AniList 检查失败：' + e.message }
  finally { busy.value = false }
}
async function downloadPack(show, index) {
  if (!canDownload(show, index)) return
  busy.value = true
  submittingKey.value = `${show.key}:${index}`
  modalFeedback.value = { success: true, message: `正在重新核验 ${show.title} ${seasonText(show.packs[index])} 并提交 MoviePilot，请稍候…` }
  try {
    const result = await call('download', { lane: active.value, key: show.key, pack_index: index })
    notice.value = result?.success ? result.message : ''
    error.value = result?.success ? '' : result?.message || '提交失败'
    modalFeedback.value = { success: !!result?.success,
      message: `${result?.message || '提交失败'}${result?.download_id ? `（任务 ID：${result.download_id}）` : ''}` }
    await refresh()
  } catch (e) { error.value = `提交失败：${e?.message || e}`; modalFeedback.value = { success: false, message: error.value } }
  finally { busy.value = false; submittingKey.value = '' }
}
async function refreshCatalog() {
  try {
    const result = await call('catalog/refresh')
    notice.value = result?.message || ''
    error.value = result?.success ? '' : notice.value
    await refresh()
  } catch (e) { error.value = `同步动漫目录失败：${e?.message || e}` }
}
async function downloadCatalogSeason(show, season) {
  const key = `${show.tmdb_id}:S${String(season.number).padStart(2, '0')}`
  if (catalogActions.value[key]?.status === 'searching') return
  catalogActions.value[key] = { status: 'searching', message: '正在查找资源' }
  try {
    const result = await call('catalog/download', { tmdb_id: show.tmdb_id, season: season.number, lane: active.value === 'missing_tv' ? 'random' : 'anime' })
    notice.value = result?.success ? result.message : ''
    error.value = result?.success ? '' : result?.message || '提交失败'
    await refresh()
  } catch (e) { error.value = `提交失败：${e?.message || e}`; await refresh() }
}
async function removeCandidate(show) {
  const result = await call('candidate/remove', { lane: active.value, key: show.key })
  modalFeedback.value = { success: !!result?.success, message: result?.message || '移除失败' }
  if (result?.success) await refresh()
}
onMounted(() => { refresh(); timer = setInterval(() => {
  refresh()
  if (active.value === 'anime' && catalogSource.value === 'tmdb' && !catalogLoading.value) loadCatalog()
  if (isMissing.value) loadMissing()
}, 30000) })
onUnmounted(() => clearInterval(timer))
</script>

<template>
  <main class="tv-root">
    <header><div><h2>智能下载电视剧资源_惹咪之北 <small style="cursor:pointer;text-decoration:underline;" title="点击检查并更新到 GitHub 最新版" @click="openUpdate">v{{ runtimeVersion }} ↻</small></h2><p>独立于电影插件 · 完整季度核验</p></div></header>
    <section v-if="!ready" class="unlock"><h3>正在读取插件数据</h3><p>无需额外密码，使用 MoviePilot 当前登录状态。</p><button :disabled="busy" @click="refresh">重试</button></section>
    <template v-else>
      <nav><button v-for="(name, key) in labels" :key="key" :class="{ selected: active === key }" @click="active = key">{{ name }}</button></nav>
      <div class="notice" v-if="notice">{{ notice }}</div><div class="error" v-if="error">{{ error }}</div>
      <section v-if="isLane" class="overview">
        <div class="card"><label>插件总开关</label><strong>{{ config.enabled ? '已开启' : '已关闭' }}</strong><small>在“通用与 Telegram 设置”中修改</small></div>
        <div class="card"><label>{{ labels[active] }}正在等确认</label><strong>{{ Object.keys(detail.pending || {}).length }}</strong><small>下一轮到期自动撤回</small></div>
        <div class="card"><label>上次运行</label><strong class="date">{{ detail.last_run_at || '尚未运行' }}</strong><small>上轮推送/提交 {{ detail.last_count || 0 }} 部</small></div>
        <div class="card"><label>下次运行</label><strong class="date">{{ detail.next_run_at ? new Date(detail.next_run_at * 1000).toLocaleString('sv-SE').slice(0, 16) : '待启动' }}</strong><small>每分钟检查到期</small></div>
      </section>
      <section v-if="isLane" class="settings" @input="dirty = true" @change="dirty = true"><h3>{{ labels[active] }}设置</h3>
        <div class="grid"><label>启用此分类<input v-model="lane.enabled" type="checkbox"></label>
          <label>推送方式<select v-model="lane.mode"><option value="manual">手动确认</option><option value="auto">自动下载</option></select></label>
          <label>推送间隔（分钟）<input v-model.number="lane.interval_minutes" type="number" min="5" max="1440"></label>
          <label>每轮数量（部）<input v-model.number="lane.batch_size" type="number" min="1" max="20"></label>
          <label>同时下载上限（部）<input v-model.number="lane.max_active_downloads" type="number" min="1" max="30"></label>
          <label v-if="active === 'annual'">首播年份<input v-model.number="lane.year" type="number" min="1950" max="2100"></label></div>
        <p v-if="active === 'anime'">动漫收录日本、韩国及欧美地区的动画剧集；不含动漫电影。</p>
        <p v-else-if="active === 'annual'">按剧集首播年份筛选，避免把更新季误认作当年新剧。</p>
        <details class="rules"><summary>查看筛选与推送规则</summary><p>手动模式：本轮发出带下载按钮的推荐；间隔到期后撤回旧消息并换新一批。未点击的剧集不会加入“不推送”名单。</p>
        <p>沿用 MoviePilot 搜索规则及中文字幕核验，同等条件优先做种多的资源。整季未入库且已播完才允许完整季包；缺集或更新中只允许已播缺集的单集种子，无单集就跳过。搜索前和提交前均实时核对 Emby，查库失败不下载。</p>
        <p>PT 搜索不设插件自造的每日/每轮查询上限；近 24 小时实际搜索 {{ ptUsage.search_24h || 0 }} 次、种子核验 {{ ptUsage.token_24h || 0 }} 次。重复候选 24 小时内跳过，请求之间至少间隔 30 秒，站点真实限流或获取种子失败时冷却 1 小时。已入库及正在下载的季度先跳过。</p>
        <p>同账号电影插件近 24 小时另有普通查询 {{ ptUsage.movie_search_24h || 0 }} 次、年度查询 {{ ptUsage.movie_annual_24h || 0 }} 次；站点额度由所有插件共同消耗。</p></details>
        <div class="actions"><button :disabled="busy" @click="save">保存设置</button><button class="secondary" :disabled="busy || !config.enabled || !lane.enabled" @click="run">立即运行此分类</button><button class="ghost" @click="refresh">刷新</button></div>
      </section>
      <section v-if="isLane" class="quick-cards">
        <button class="quick-card" @click="dialog = 'active'"><span>⏬ {{ labels[active] }}正在下载</span><strong>{{ laneActive.length }} 部</strong><small>点击查看实时任务</small></button>
        <button class="quick-card" @click="dialog = 'candidates'; modalFeedback = null"><span>📺 {{ labels[active] }}候选列表</span><strong>{{ candidates.length }} 部</strong><small>海报、完整季度、做种人数和单包下载</small></button>
        <button class="quick-card" @click="dialog = 'history'"><span>⬇️ {{ labels[active] }}入库记录</span><strong>{{ laneHistory.length }} 条</strong><small>仅显示已下载且 Emby 已入库的季度</small></button>
        <button class="quick-card" @click="dialog = 'logs'"><span>🧾 {{ labels[active] }}日志</span><strong>{{ laneLogs.length }} 条</strong><small>点击查看本分类运行与错误记录</small></button>
      </section>
      <section v-if="isMissing" class="anime-library">
        <div class="catalog-heading"><h3>{{ labels[active] }}</h3><button :disabled="missingMeta.scanning" @click="scanMissing">{{ missingMeta.scanning ? '后台核对中…' : '扫描下一批（50 部）' }}</button><button class="ghost" @click="loadMissing">刷新</button></div>
        <p>从 Emby 已有剧集核对已播缺集，不搜索 PT。点击补集才搜索单集种子；查库失败、已在下载或编号不明确时不提交。</p>
        <small>{{ missingMeta.scan?.message || '点击扫描，分批建立缺集列表' }}</small>
        <div class="anime-grid"><article v-for="show in missingItems" :key="show.tmdb_id" class="anime-card"><img v-if="show.poster" :src="show.poster" loading="lazy" :alt="show.title"><div class="anime-card-body"><strong>{{ show.title }}</strong><div v-for="season in show.seasons" :key="season.number" class="pack"><div><strong>{{ season.label }}</strong><small :title="missingEpisodes(season)">缺 {{ season.missing_numbers?.length }} 集：{{ missingEpisodes(season) }}</small><button :disabled="!config.enabled || catalogActions[`${show.tmdb_id}:${season.label}`]?.status === 'searching'" @click="downloadCatalogSeason(show, season)">补缺集（单集）</button><small>{{ catalogActions[`${show.tmdb_id}:${season.label}`]?.message }}</small></div></div></div></article></div>
        <div class="actions"><button :disabled="missingPage <= 1" @click="missingPage--; loadMissing()">上一页</button><span>第 {{ missingPage }} / {{ missingMeta.total_pages || 1 }} 页 · 共 {{ missingMeta.matched || 0 }} 部</span><button :disabled="missingPage >= (missingMeta.total_pages || 1)" @click="missingPage++; loadMissing()">下一页</button></div>
      </section>
      <section v-if="active === 'anime'" class="anime-library">
        <div class="catalog-filters source-switch"><button :class="{selected:catalogSource === 'tmdb'}" @click="catalogSource = 'tmdb'">TMDB 本地资料库</button><button :class="{selected:catalogSource === 'anilist'}" @click="catalogSource = 'anilist'">AniList 动漫目录</button></div>
        <details v-if="catalogSource === 'anilist'" class="anilist-settings"><summary>AniList API 与账号设置（可选）</summary>
          <p>官方接口：https://graphql.anilist.co。公开动漫资料无需密钥；不填写账号密码。下面仅配置和检查账号连接，当前季度对应仍使用 TMDB。</p>
          <label>公开用户名（可选）<input v-model="config.anilist_username" @input="dirty = true" placeholder="AniList 用户名"></label>
          <label>OAuth Access Token（可选）<input type="password" autocomplete="new-password" v-model="config.anilist_access_token" @input="dirty = true" :placeholder="config.anilist_token_set ? '已保存；留空保留' : '仅账号授权需要'"></label>
          <label><input type="checkbox" v-model="config.anilist_clear_token" @change="dirty = true">清除已保存 Token</label>
          <p><a href="https://docs.anilist.co/guide/auth/" target="_blank" rel="noopener noreferrer">官方授权说明</a> · Token 仅在服务端使用，不回传页面。</p>
          <button :disabled="busy" @click="save">保存设置</button> <button :disabled="busy || dirty" @click="checkAniList">检查连接</button>
        </details>
        <div class="catalog-heading"><div><h3>{{ catalogSource === 'tmdb' ? 'TMDB 动漫资料库' : 'AniList 日本动漫目录' }}</h3><small>更新于：{{ catalogMeta.updated_at || '尚未读取' }} <span v-if="catalogSource === 'tmdb' && catalogRefreshing">· 后台同步中…</span></small></div><button class="secondary" :disabled="catalogLoading || (catalogSource === 'tmdb' && catalogRefreshing)" @click="catalogSource === 'tmdb' ? refreshCatalog() : loadCatalog()">{{ catalogSource === 'tmdb' ? '同步目录' : '读取目录' }}</button></div>
        <div v-if="catalogSource === 'tmdb'" class="catalog-counts">收录范围：日本、韩国及欧美动画剧集，不限评分人数。<template v-if="catalogMeta.sync?.source_total">源站当前 {{ catalogMeta.sync.source_total }} 部 · 已扫描第 {{ catalogMeta.sync.scanned_page }} / {{ catalogMeta.sync.source_pages }} 页 · {{ catalogMeta.sync.cycle_complete ? '本轮目录扫描完成，后续持续复查更新' : '分批同步中' }} · {{ catalogMeta.sync.message }}</template><template v-else>等待新版首次同步。</template></div>
        <details><summary>目录如何更新？</summary><p v-if="catalogSource === 'tmdb'">SQLite 本地持久化，启用动漫分类后每 10 分钟最多同步 10 页（约 200 条）。优先补新作品；未完结详情缓存 1 天，已完结缓存 7 天；请求间隔至少 0.3 秒，本轮详情失败 3 次即停止。下次扫描源目录第 {{ catalogMeta.next_page || 1 }} 页。不含动画电影和成人条目；浏览卡片不会搜索 PT。源站数量与本地数量在增量同步期间可以不同。</p><p v-else>AniList 按热度排列，按需分页查询；结果缓存 1 小时，不全站抓取。其作品条目不等于 TMDB 季度，因此本版通过“在 TMDB 库查找”核对对应关系，不猜测季度直接下载。公开目录无需登录；账号验证使用上方设置。</p></details>
        <div class="catalog-toolbar"><input v-model="catalogSearch" placeholder="搜索动漫名称或类型"><div class="catalog-filters"><button v-for="item in catalogFilters" :key="item.key" class="secondary" :class="{ selected: catalogFilter === item.key }" @click="catalogFilter = item.key">{{ item.label }}</button></div></div>
        <div class="catalog-counts" v-if="catalogSource === 'tmdb'">本地已收录 {{ catalogMeta.total || 0 }} 部 · <span v-for="item in catalogFilters" :key="item.key">{{ item.label }} {{ catalogMeta.counts?.[item.key] || 0 }} 部　</span><small v-if="catalogSearch">（分类数量按当前搜索结果统计）</small></div>
        <div class="catalog-counts" v-else>AniList 第 {{ catalogPage }} 页 · 本页 {{ anilistCards.length }} 部 · {{ catalogMeta.has_next ? '还有下一页' : '当前查询末页' }} · {{ catalogMeta.cached ? '1 小时内缓存' : '在线结果' }}（官方总数不准确，不显示伪全库数量）</div>
        <p v-if="catalogError" class="error">{{ catalogError }}</p><p v-if="catalogLoading">正在读取目录…</p>
        <template v-if="catalogSource === 'tmdb'">
        <div class="anime-grid"><article v-for="show in visibleAnimeCatalog" :key="show.tmdb_id" class="anime-card"><img v-if="show.poster" loading="lazy" :src="show.poster" :alt="show.title"><div v-else class="anime-poster-empty">无封面</div><div class="anime-card-body"><strong>{{ show.title }}</strong><small>{{ show.original_title }} · {{ String(show.first_air_date || '').slice(0, 4) }}</small><div class="anime-tags"><span>⭐ {{ Number(show.rating || 0).toFixed(1) }}</span><span v-for="genre in (show.genres || []).filter(g => g !== '动画').slice(0, 2)" :key="genre">{{ genre }}</span></div><div class="anime-seasons"><div v-for="season in show.seasons || []" :key="season.number"><span>{{ season.label }} · {{ season.state }}<template v-if="season.episodes"> · {{ season.episodes }}集</template><small v-if="season.library_state === 'partial'">缺 {{ season.missing_episodes }} 集</small></span><span :title="seasonButton(show, season).reason"><button :disabled="seasonButton(show, season).disabled" @click="downloadCatalogSeason(show, season)">{{ seasonButton(show, season).text }}</button></span></div></div><small v-for="season in (show.seasons || []).filter(s => catalogActions[`${show.tmdb_id}:${s.label}`]?.message)" :key="season.label" class="catalog-action">{{ season.label }}：{{ catalogActions[`${show.tmdb_id}:${season.label}`].message }}</small></div></article></div>
        <p v-if="!visibleAnimeCatalog.length">{{ catalogRefreshing ? '正在同步动漫卡片，请稍后刷新。' : '此分类暂无卡片，可点击“同步目录”。' }}</p>
        </template>
        <div v-else class="anime-grid"><article v-for="show in anilistCards" :key="show.id" class="anime-card"><img loading="lazy" :src="show.coverImage?.large" :alt="show.title.native || show.title.romaji"><div class="anime-card-body"><strong>{{ show.title.native || show.title.english || show.title.romaji }}</strong><small>{{ show.title.romaji }}</small><div class="anime-tags"><span>⭐ {{ show.averageScore ? (show.averageScore / 10).toFixed(1) : '暂无' }}</span><span>{{ show.format }}</span><span>{{ show.seasonYear || '年份待定' }}</span></div><p>{{ {RELEASING:'更新中',FINISHED:'已完结',NOT_YET_RELEASED:'未播出',HIATUS:'暂停',CANCELLED:'已取消'}[show.status] || show.status }} · {{ show.episodes || '待定' }} 集</p><small v-if="show.nextAiringEpisode">下一集：第 {{ show.nextAiringEpisode.episode }} 集</small><div class="anime-tags"><span v-for="genre in show.genres.slice(0,3)" :key="genre">{{ genre }}</span></div><button @click="findInTmdb(show)">在 TMDB 库查找</button><p><a :href="show.siteUrl" target="_blank" rel="noopener noreferrer">AniList 详情 ↗</a></p></div></article></div>
        <div v-if="catalogSource === 'tmdb'" class="catalog-counts">入库状态后台核对，缓存 15 分钟；待核对 {{ catalogMeta.inventory_unknown || 0 }} 部{{ catalogMeta.inventory_refreshing ? '，核对中…' : '' }}。未入库包含缺任意一集的作品，不包含待核对条目。更新中季度仅手动订阅，由 MP 规则追更。<strong v-if="catalogMeta.inventory_error">{{ catalogMeta.inventory_error }}</strong></div>
        <div v-if="catalogSource === 'tmdb'" class="catalog-counts">
          <strong>当前筛选：{{ catalogFilterLabel }}{{ catalogFilter === 'high' ? '（评分 ≥ 8）' : '' }}<template v-if="catalogSearch"> · 搜索“{{ catalogSearch }}”</template> · 符合 {{ catalogMeta.matched || 0 }} 部</strong>
          <span> / 全库已收录 {{ catalogMeta.total || 0 }} 部（目录数量，不是下载数量）</span>
          <button v-if="catalogFilter !== 'all' || catalogSearch" class="secondary" @click="clearCatalogFilters">查看全部 {{ catalogMeta.total || 0 }} 部</button>
        </div>
        <div class="actions catalog-pagination">
          <span>第 {{ catalogPage }} / {{ catalogTotalPages ?? '未知' }} 页 · 每页 50 部<span v-if="catalogSource === 'tmdb'"> · 当前“{{ catalogFilterLabel }}”{{ catalogSearch ? '搜索结果' : '' }} {{ catalogMeta.matched || 0 }} 部 / 全库 {{ catalogMeta.total || 0 }} 部</span></span>
          <button :disabled="catalogPage <= 1 || catalogLoading" @click="goCatalogPage(1)">首页</button>
          <button :disabled="catalogPage <= 1 || catalogLoading" @click="turnCatalogPage(-1)">上一页</button>
          <button v-for="page in neighboringPages" :key="page" :class="{secondary: page !== catalogPage}" :disabled="catalogLoading" @click="goCatalogPage(page)">{{ page }}</button>
          <button :disabled="!catalogMeta.has_next || catalogLoading" @click="turnCatalogPage(1)">下一页</button>
          <button v-if="catalogTotalPages" :disabled="catalogPage >= catalogTotalPages || catalogLoading" @click="goCatalogPage(catalogTotalPages)">末页</button>
          <label>跳至 <input v-model.number="catalogJump" type="number" min="1" :max="catalogTotalPages ?? 100" style="width:75px" @keyup.enter="goCatalogPage(catalogJump)"> 页</label>
          <button :disabled="catalogLoading" @click="goCatalogPage(catalogJump)">跳转</button>
        </div>
      </section>
      <section v-if="active === 'common'" class="settings" @input="dirty = true" @change="dirty = true"><h3>通用与 Telegram 设置</h3>
        <div class="grid"><label>插件总开关<input v-model="config.enabled" type="checkbox"></label>
          <div><VSelect v-model="config.site_ids" :items="siteOptions" item-title="title" item-value="value" label="资源搜索站点（可多选）" multiple chips closable-chips density="compact" variant="outlined" no-data-text="MoviePilot 暂无已启用的私有 PT 站点" hint="读取 MoviePilot 已启用的私有 PT 站点；不勾选则使用全部可用 PT 站点" persistent-hint @update:model-value="dirty = true" /></div></div>
        <p>以下三项由随机、按年、动漫共用；请使用独立于 MoviePilot 原有机器人的 Token。</p>
        <div class="disk-guard" :class="{ danger: !diskStatus.allowed }"><strong>磁盘空间保护：{{ diskStatus.message || '等待检测' }}</strong><div class="grid"><label>启用保护<input v-model="config.disk_guard_enabled" type="checkbox"></label><label>检测路径<input v-model="config.disk_guard_path"></label><label>停止新增（G）<input v-model.number="config.disk_stop_gb" type="number" min="1"></label><label>恢复新增（G）<input v-model.number="config.disk_resume_gb" type="number" min="2"></label></div></div>
        <div class="grid"><label>Telegram 机器人 Token<input v-model.trim="config.telegram_bot_token" type="password" :placeholder="config.telegram_token_set ? '已保存；留空则保持原 Token' : '从 BotFather 获取'"></label>
          <label>管理员数字 ID<input v-model.trim="config.telegram_admin_id" placeholder="例如 123456789"></label>
          <label>接收频道 ID 或 @频道用户名<input v-model.trim="config.telegram_channel_id" placeholder="例如 -1001234567890"></label></div>
        <p>机器人须是频道管理员并有发帖、删帖权限。频道所有成员可看推荐，但只有指定管理员点击季度下载按钮才会提交；出现 chat not found 时请检查频道 ID 和机器人是否已加入频道。</p>
        <div class="actions"><button :disabled="busy" @click="save">保存通用设置</button><button class="secondary" :disabled="busy || dirty || !config.telegram_token_set" @click="checkTelegram">检查 Telegram 连接</button></div>
      </section>
      <section v-if="active === 'common'" class="quick-cards"><button class="quick-card" @click="dialog = 'logs'"><span>🧾 通用与 Telegram 日志</span><strong>{{ laneLogs.length }} 条</strong><small>点击弹窗查看连接与设置记录</small></button></section>
    </template>
    <div class="error" v-if="!ready && error">{{ error }}</div>
    <div v-if="ready && dialog" class="modal-backdrop" @click.self="dialog = ''">
      <section class="modal"><header class="modal-head"><h3>{{ dialog === 'logs' ? `${labels[active]}日志` : dialog === 'history' ? `${labels[active]}入库记录` : dialog === 'active' ? `${labels[active]}正在下载` : `${labels[active]}候选列表` }}</h3><button class="ghost" @click="dialog = ''">关闭</button></header>
        <div v-if="dialog === 'logs'" class="modal-body"><div class="log" v-for="(row, index) in laneLogs" :key="index"><time>{{ row.time }}</time><b>{{ row.type }}</b><span>{{ row.message }}</span></div><p v-if="!laneLogs.length">此分类暂无日志。</p></div>
        <div v-else-if="dialog === 'active'" class="modal-body"><div v-for="row in laneActive" :key="row.download_id" class="history-row"><img v-if="row.poster" :src="row.poster" class="poster" :alt="row.title"><div class="show-main"><strong>{{ row.title }}</strong><div class="history-meta">{{ (row.seasons || []).join(' / ') }}</div></div></div><p v-if="!laneActive.length">此分类当前没有正在下载的任务。</p></div>
        <div v-else-if="dialog === 'history'" class="modal-body"><p>仅显示本插件提交、下载完成且 Emby 已发现对应季度的任务。</p>
          <input v-model="historySearch" class="history-search" placeholder="搜索剧名、季度或站点">
          <div v-for="(row, index) in visibleHistory" :key="`${row.download_id || row.title}:${row.submitted_at}:${index}`" class="history-row"><img v-if="row.poster" :src="row.poster" :alt="row.title" class="poster"><div v-else class="poster empty">无海报</div>
            <div class="show-main"><div class="show-title">{{ row.title }}</div><div class="history-meta">已下载季度：{{ (row.seasons || []).join(' / ') }} · {{ row.mode === 'manual' ? '手动确认' : '自动下载' }}</div>
              <small>Emby 入库确认：{{ String(row.emby_imported_at || '').replace('T', ' ').slice(0, 16) }}</small><small v-if="row.site_name">{{ row.site_name }}<template v-if="row.seeders != null"> · 做种 {{ row.seeders }}</template></small></div></div>
          <p v-if="!filteredHistory.length">此分类暂无匹配的下载记录。</p><div v-else class="history-pages"><span>共 {{ filteredHistory.length }} 条 · 第 {{ historyPage }}/{{ historyPages }} 页</span><button class="ghost" :disabled="historyPage <= 1" @click="historyPage--">上一页</button><button class="ghost" :disabled="historyPage >= historyPages" @click="historyPage++">下一页</button></div></div>
        <div v-else class="modal-body"><div v-if="modalFeedback" :class="modalFeedback.success ? 'notice' : 'error'" role="status">{{ modalFeedback.message }}</div><p>从第一季开始逐季推荐：只有前一季完整入库 Emby，才推荐下一季。只接受带中文字幕标记的完整季 PT 大包；下载前会再次核验。</p>
          <div v-for="show in candidates" :key="show.key || show.tmdb_id" class="show-row"><img v-if="show.poster" :src="show.poster" :alt="show.title" class="poster"><div v-else class="poster empty">无海报</div>
            <div class="show-main"><div class="show-title">{{ show.title }} <span v-if="show.rating">⭐ {{ Number(show.rating).toFixed(1) }}</span><button v-if="active === 'anime' && show.key" class="ghost remove-candidate" @click="removeCandidate(show)">移除候选</button></div><div class="status">{{ show.status === 'submitted' ? '已提交' : show.status === 'expired' ? '已到期' : '等待手动确认' }}</div>
              <div v-for="(pack, index) in show.packs || []" :key="index" class="pack"><div><strong>{{ seasonText(pack) }}</strong> · {{ pack.site_name }} · 做种 {{ pack.seeders }}<small>{{ pack.title }}</small></div><button :disabled="busy || !canDownload(show, index)" @click="downloadPack(show, index)">{{ submittingKey === `${show.key}:${index}` ? '正在核验并提交…' : (show.submitted_indices || []).includes(index) || show.status === 'submitted' ? '已提交 MP' : show.status === 'expired' ? '已到期' : '推送给 MP 下载' }}</button></div>
            </div></div><p v-if="!candidates.length">暂无已核实完整季度的候选。请运行此分类并稍后刷新。</p></div>
      </section>
    </div>
  </main>
    <div v-if="updateDialog" class="overlay" @click.self="updateDialog = false"><div class="dialog" role="dialog" aria-modal="true"><header><div><h3>检查 GitHub 插件更新</h3></div><button class="secondary" @click="updateDialog = false">关闭</button></header><div style="padding:12px 0;line-height:1.7;"><p v-if="updateBusy">正在连接 GitHub...</p><p v-else-if="updateErr" style="color:#f87171;">{{ updateErr }}</p><template v-else-if="updateInfo"><p>当前版本：v{{ updateInfo.current_version }} ｜ GitHub 最新版：v{{ updateInfo.latest_version }} {{ updateInfo.has_update ? '（有新版本）' : '（已是最新）' }}</p><p v-if="updateInfo.changelog">{{ updateInfo.changelog }}</p><button :disabled="updateBusy" @click="applyUpdate">{{ updateInfo.has_update ? `一键更新到 v${updateInfo.latest_version}` : '强制重新覆盖安装' }}</button></template></div></div></div>
</template>

<style scoped>
.tv-root{font-family:Arial,'Microsoft YaHei',sans-serif;color:#e8e8f2;background:#11131d;min-height:700px;padding:24px;box-sizing:border-box}
.quick-cards{display:flex;gap:14px;margin-top:17px;flex-wrap:wrap}.quick-card{display:flex;flex-direction:column;align-items:flex-start;gap:8px;background:#1c202e;border:1px solid #303548;min-width:250px;text-align:left}.quick-card strong{font-size:22px}.quick-card small{font-size:12px}.modal-backdrop{position:fixed;inset:0;background:#000b;display:flex;align-items:center;justify-content:center;z-index:9999;padding:20px}.modal{width:min(1100px,100%);max-height:88vh;background:#151823;border:1px solid #353a50;border-radius:14px;display:flex;flex-direction:column;padding:18px}.modal-head{flex-shrink:0}.modal-head h3{margin:0}.modal-body{overflow:auto;padding:12px 4px}.show-row{display:flex;gap:18px;border-bottom:1px solid #363a4a;padding:15px 0}.poster{width:75px;height:110px;object-fit:cover;border-radius:6px;flex:none}.poster.empty{background:#303546;display:grid;place-items:center;font-size:12px;color:#aaa}.show-main{min-width:0;flex:1}.show-title{font-size:17px;font-weight:bold}.show-title span{color:#ebc76b;font-size:14px}.status{color:#9ba7c9;font-size:12px;margin:4px 0 12px}.pack{display:flex;justify-content:space-between;align-items:center;gap:16px;border-top:1px solid #303548;padding:9px 0;font-size:13px}.pack>div{min-width:0;overflow-wrap:anywhere}.pack small{display:block;margin-top:4px}.pack button{flex:none;font-size:12px;padding:8px 12px}
.history-search{width:100%;box-sizing:border-box;margin:4px 0 12px}.history-row{display:flex;gap:16px;border-top:1px solid #363a4a;padding:12px 0}.history-row .poster{height:90px;width:62px}.history-row small{display:block;margin-top:5px;overflow-wrap:anywhere}.history-meta{font-size:13px;color:#a2a7ba;margin-top:6px}.history-pages{display:flex;align-items:center;justify-content:flex-end;gap:10px;margin-top:14px;font-size:13px;color:#a2a7ba}
.anime-library{background:#1c202e;border:1px solid #303548;border-radius:12px;padding:20px;margin-top:18px}.catalog-heading{display:flex;justify-content:space-between;gap:16px;align-items:flex-start}.catalog-heading h3{margin:0 0 5px}.catalog-heading p{margin:0 0 5px}.catalog-heading button{flex:none}.catalog-toolbar{display:flex;gap:12px;align-items:center;flex-wrap:wrap;margin:18px 0}.catalog-toolbar input{min-width:220px;flex:1}.catalog-filters{display:flex;gap:6px;flex-wrap:wrap}.catalog-filters button{padding:7px 10px;font-size:12px}.catalog-filters button.selected{background:#884be9;color:#fff}.anime-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(270px,1fr));gap:14px}.anime-card{background:#151823;border:1px solid #353a50;border-radius:10px;overflow:hidden;display:flex;min-height:245px}.anime-card>img,.anime-poster-empty{width:105px;height:100%;object-fit:cover;flex:none;background:#303546}.anime-poster-empty{display:grid;place-items:center;color:#aaa;font-size:12px}.anime-card-body{padding:11px;min-width:0;flex:1}.anime-card-body strong{display:block;font-size:15px}.anime-card-body small{display:block;margin-top:4px;overflow-wrap:anywhere}.anime-tags{display:flex;gap:5px;flex-wrap:wrap;margin:9px 0}.anime-tags span{font-size:11px;border-radius:5px;padding:3px 5px;background:#2b3042;color:#d2d7e7}.anime-seasons{max-height:130px;overflow:auto}.anime-seasons>div{display:flex;align-items:center;justify-content:space-between;gap:5px;border-top:1px solid #303548;padding:5px 0;font-size:11px}.anime-seasons button{font-size:11px;padding:5px 7px;flex:none}.catalog-action{color:#c9a8ff!important}
header{display:flex;align-items:center;justify-content:space-between;border-bottom:1px solid #333745;padding-bottom:16px}h2{margin:0;font-size:22px}h2 small{font-size:12px;color:#a56cff}h3{margin:0 0 18px}p,small{color:#a2a7ba}header p{margin:5px 0 0}nav{display:flex;gap:12px;margin:20px 0}button{cursor:pointer;border:0;border-radius:7px;padding:10px 17px;background:#884be9;color:white;font-weight:600}button:disabled{opacity:.4;cursor:not-allowed}nav button,.secondary{background:#252137;color:#b78cff}nav button.selected{background:#884be9;color:white}.ghost{background:#282d3b;color:#ddd}.overview{display:grid;grid-template-columns:repeat(4,minmax(170px,1fr));gap:12px}.card,.settings,.unlock{background:#1c202e;border:1px solid #303548;border-radius:12px;padding:19px}.card{display:flex;flex-direction:column;gap:9px;min-height:105px}.card label{color:#9da5c0}.card strong{font-size:26px}.card strong.date{font-size:17px}.card input{align-self:flex-start}.settings{margin-top:17px}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:15px}.grid label{display:flex;flex-direction:column;gap:8px;color:#b9bed0}input:not([type=checkbox]),select{background:#141824;border:1px solid #4b5269;color:#f0f0fa;border-radius:7px;padding:10px;font-size:15px}input[type=checkbox]{width:20px;height:20px;accent-color:#9454f1}.actions{display:flex;gap:10px;margin-top:16px}.unlock{max-width:440px;margin:55px auto}.unlock input{margin-right:10px}.notice,.error{border-radius:7px;padding:11px;margin:12px 0}.notice{background:#143a35;color:#83e5ca}.error{background:#49202a;color:#ffb0bf}.log{display:flex;gap:12px;border-top:1px solid #333847;padding:10px 0;font-size:13px}.log time{min-width:135px;color:#8ea6da}.log b{min-width:60px;color:#a874f0}.log span{overflow-wrap:anywhere}@media(max-width:850px){.overview{grid-template-columns:repeat(2,1fr)}.tv-root{padding:12px}}
.source-switch{margin-bottom:18px}.catalog-counts{padding:12px;background:#252b3d;border-radius:8px;margin-bottom:14px;line-height:1.8;font-size:13px}.anilist-settings{margin:12px 0}.anime-grid{grid-template-columns:repeat(5,minmax(0,1fr));gap:12px}
.anime-card{flex-direction:column}
.anime-card>img,.anime-poster-empty{width:100%;height:auto;aspect-ratio:2/3;object-fit:cover}
.anime-seasons{max-height:190px}
.rules{margin:12px 0;color:#a2a7ba}.rules summary{cursor:pointer;color:#c8a8ff;font-weight:600}.rules p{margin:8px 0}
.disk-guard{margin:16px 0;padding:14px;border:1px solid #435d4b;border-radius:8px}.disk-guard.danger{border-color:#a94451;color:#ffb0bf}.disk-guard .grid{margin-top:12px}
.remove-candidate{float:right;padding:5px 8px;font-size:12px}
@media(max-width:950px){.anime-grid{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media(max-width:650px){.anime-grid{grid-template-columns:1fr}}
</style>
