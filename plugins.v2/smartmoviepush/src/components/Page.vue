<script setup>
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'

const props = defineProps({
  api: { type: Object, default: () => ({}) },
})

const loading = ref(false)
const error = ref('')
const message = ref('')
function formatRunTime(value) {
  if (!value) return ''
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return ''
  const parts = Object.fromEntries(new Intl.DateTimeFormat('en-US', {
    timeZone: 'Asia/Shanghai', year: 'numeric', month: 'numeric', day: 'numeric',
    hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
  }).formatToParts(date).map(part => [part.type, part.value]))
  return `${parts.year}.${parts.month}.${parts.day} ${parts.hour}:${parts.minute}`
}
function formatLogTime(value) {
  if (!value) return ''
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return ''
  const parts = Object.fromEntries(new Intl.DateTimeFormat('en-US', {
    timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
  }).formatToParts(date).map(part => [part.type, part.value]))
  return `${parts.year}-${parts.month}-${parts.day} ${parts.hour}:${parts.minute}`
}
const accessReady = ref(false)
const accessPassword = ref('')
const accessToken = ref('')
const accessTokenKey = 'smartmoviepush_access_token'
const activePage = ref('random')
const pageRoot = ref(null)
function switchPage(page) {
  activePage.value = page
  nextTick(() => {
    let node = (pageRoot.value?.$el || pageRoot.value)?.parentElement
    while (node && node !== document.body) {
      const style = window.getComputedStyle(node)
      if (/(auto|scroll)/.test(style.overflowY) && node.scrollHeight > node.clientHeight + 2) node.scrollTop = 0
      node = node.parentElement
    }
  })
}
const dialog = ref('')
const dialogSource = ref('all')
const dialogOpen = computed({
  get: () => Boolean(dialog.value),
  set: value => { if (!value) dialog.value = '' },
})
const queueSearch = ref('')
const queueFilter = ref('pending')
const noResourceSearch = ref('')
const noResourceAgeTab = ref('all')
const noResourceSubFilter = ref('all')
const noResourceSelected = ref([])
const historySearch = ref('')
const historyPeriod = ref('all')
const historyDate = ref('')
const historyStatus = ref('all')
const historyPage = ref(1)
const historyPageSize = ref(100)
const historySource = ref('all')
const historyBusy = ref(false)
const historyView = ref({ dates: [], items: [], total: 0, page: 1 })
const monthlyForm = ref({ task_id: '', year: new Date().getFullYear(), month: 0, min_score: 7, min_votes: 50 })
const monthlyView = ref({ task: {}, items: [], counts: {}, total: 0, page: 1 })
const monthlyTaskId = ref('')
const monthlyArchiveKey = ref('')
const monthlyArchiveYear = ref(0)
const monthlyArchiveMonth = ref(0)
const archiveYear = ref(new Date().getFullYear())
const archiveYearOptions = Array.from({ length: new Date().getFullYear() - 1899 }, (_, index) => new Date().getFullYear() - index)
const monthlySearch = ref('')
const monthlyStatus = ref('all')
const monthlyPage = ref(1)
const monthlyPageSize = ref(20)
const monthlyMinScore = ref(7)
const annualReleaseMonth = ref(0)
const annualCategory = ref('all')
const monthlyEditMode = ref(false)
const monthlySelected = ref([])
const monthlyBusy = ref(false)
const monthlyStatusOptions = [
  { title: '全部', value: 'all', color: 'primary' },
  { title: '只看未下载', value: 'not_downloaded', color: 'info' },
  { title: '候选', value: 'candidate', color: 'info' },
  { title: '等候下载', value: 'queued', color: 'warning' },
  { title: '无资源', value: 'no_resource', color: 'warning' },
  { title: '正在下载', value: 'downloading', color: 'info' },
  { title: '未下载完成', value: 'unfinished', color: 'secondary' },
  { title: '待入库', value: 'awaiting_library', color: 'info' },
  { title: '已整理', value: 'organized', color: 'warning' },
  { title: '已整理未入库', value: 'organized_not_ingested', color: 'error' },
  { title: 'Emby 已入库', value: 'emby_all', color: 'success' },
  { title: '已推送', value: 'pushed', color: 'primary' },
  { title: '不再推送', value: 'suppressed', color: 'error' },
]
const monthlyStatusMeta = Object.fromEntries(monthlyStatusOptions.map(item => [item.value, item]))
function monthlyStatusLabel(item) {
  if (item.status === 'queued') return item.queue_source === 'annual' ? '已在年度下载队列' : '已在随机下载队列'
  if (item.status === 'no_resource') return '连续 3 次未找到资源'
  if (item.status === 'downloading') return item.download_source === 'annual' ? '年度正在下载' : item.download_source === 'random' ? '随机正在下载' : '其他方式正在下载'
  if (item.status === 'emby_ingested') return 'Emby 已入库'
  if (item.status === 'library') return 'Emby 已入库（其他来源）'
  return monthlyStatusMeta[item.status]?.title || item.status
}
function monthlyStatusColor(item) {
  return ['emby_ingested', 'library'].includes(item.status) ? 'success' : monthlyStatusMeta[item.status]?.color || 'secondary'
}
const annualEntry = computed(() => {
  const year = Number(archiveYear.value)
  const archives = (state.value.monthly_archives || []).filter(item => Number(item.year) === year && Number(item.month) === 0)
  const tasks = (state.value.monthly_tasks || []).filter(item => Number(item.year) === year && Number(item.month) === 0)
  const latest = archives.reduce((current, item) => !current || String(item.scanned_at || '') > String(current.scanned_at || '') ? item : current, null)
  const scanTask = tasks.find(item => item.scan_state === 'running') || tasks.find(item => item.scan_state === 'pending')
  const failedTask = scanTask ? null : tasks.find(item => item.scan_state === 'error')
  return { year, month: 0, latest, tasks, scanTask, failedTask, minimum: latest?.min_score ?? 7,
    scans: archives.reduce((total, item) => total + Number(item.scan_count || 1), 0),
    movies: Number(latest?.month_candidate_count || latest?.candidate_count || 0) }
})
const yearScanBadges = computed(() => {
  const badges = new Map()
  for (const archive of state.value.monthly_archives || []) {
    if (Number(archive.month) !== 0) continue
    const year = Number(archive.year)
    const badge = badges.get(year) || { scans: 0, status: '' }
    badge.scans += Number(archive.scan_count || 1)
    badges.set(year, badge)
  }
  for (const task of state.value.monthly_tasks || []) {
    if (Number(task.month) !== 0) continue
    const year = Number(task.year)
    const badge = badges.get(year) || { scans: 0, status: '' }
    if (task.scan_state === 'running' || (task.scan_state === 'pending' && badge.status !== 'running') || (task.scan_state === 'error' && !badge.status)) badge.status = task.scan_state
    badges.set(year, badge)
  }
  return badges
})
function yearScanBadge(year) {
  const badge = yearScanBadges.value.get(Number(year)) || { scans: 0, status: '' }
  if (badge.status === 'running') return { text: `正在扫第 ${badge.scans + 1} 次`, color: 'info' }
  if (badge.status === 'pending') return { text: `等待第 ${badge.scans + 1} 次`, color: 'warning' }
  if (badge.status === 'error') return { text: badge.scans ? `扫描失败 · 已扫 ${badge.scans} 次` : '扫描失败', color: 'error' }
  return badge.scans ? { text: `已扫 ${badge.scans} 次`, color: 'success' } : { text: '未扫描', color: 'secondary' }
}
const selectedMonthTasks = computed(() => (state.value.monthly_tasks || []).filter(item =>
  Number(item.year) === Number(monthlyArchiveYear.value || monthlyView.value.task?.year)
  && Number(item.month) === Number(monthlyArchiveMonth.value || monthlyView.value.task?.month)))
const monthlyCanDownload = item => ['candidate', 'pushed'].includes(item.status)
function selectMonthlyPage() {
  const values = new Set(monthlySelected.value)
  for (const item of monthlyView.value.items || []) {
    if (!monthlyCanDownload(item)) continue
    const id = String(item.douban_id)
    values.add(id)
  }
  monthlySelected.value = [...values]
}
function toggleMonthlyMovie(item, checked) {
  const id = String(item.douban_id)
  monthlySelected.value = checked
    ? [...new Set([...monthlySelected.value, id])]
    : monthlySelected.value.filter(value => value !== id)
}
const posterUrl = path => typeof path === 'string' && /^\/[a-zA-Z0-9_./-]+$/.test(path) ? `https://image.tmdb.org/t/p/w342${path}` : ''
const movieTitle = item => item.display_title || item.title || `TMDB ${item.douban_id}`
const historyPeriodOptions = [
  { title: '全部记录', value: 'all' },
  { title: '今天', value: 'today' },
  { title: '昨天', value: 'yesterday' },
  { title: '本周', value: 'week' },
  { title: '本月', value: 'month' },
  { title: '上个月', value: 'last_month' },
  { title: '今年', value: 'year' },
  { title: '指定日期', value: 'date' },
]
const historyStatusOptions = [
  { title: '全部', value: 'all', color: 'primary' },
  { title: 'Emby 已入库', value: 'emby_ingested', color: 'success' },
  { title: '待入库', value: 'awaiting_library', color: 'info' },
  { title: '未下载完成', value: 'unfinished', color: 'secondary' },
  { title: '已整理', value: 'organized', color: 'warning' },
  { title: '整理失败', value: 'organize_failed', color: 'error' },
  { title: '已整理未入库', value: 'organized_not_ingested', color: 'error' },
]
const historyStatusMeta = Object.fromEntries(historyStatusOptions.map(item => [item.value, item]))
const historyDateOptions = computed(() => [
  { title: '全部日期', value: '' },
  ...(historyView.value.dates || []).map(date => ({ title: date, value: date })),
])
const suppressedSearch = ref('')
const sortedSuppressed = computed(() => {
  const list = Array.isArray(state.value?.suppressed) ? [...state.value.suppressed] : []
  return list.sort((a, b) => {
    const ta = String(a?.suppressed_at || a?.created_at || a?.time || a?.at || '')
    const tb = String(b?.suppressed_at || b?.created_at || b?.time || b?.at || '')
    if (tb !== ta) return tb.localeCompare(ta)
    return Number(b?.tmdb_id || 0) - Number(a?.tmdb_id || 0)
  })
})
const logSearch = ref('')
const logSource = ref('random')
const logsRefreshing = ref(false)
const logsRefreshedAt = ref('')
const pageSizes = [
  { value: 100, title: '100' },
  { value: 200, title: '200' },
  { value: 500, title: '500' },
  { value: 1000, title: '1000' },
  { value: -1, title: '全部' },
]
const tableItemsPerPage = ref(100)
const annualLogCategories = new Set(['年度下载', '年度筛选'])
function isAnnualLog(item) { return annualLogCategories.has(item.category) }
const randomLogs = computed(() => (state.value.logs || []).filter(item => !isAnnualLog(item)))
const annualLogs = computed(() => (state.value.logs || []).filter(isAnnualLog))
const visibleLogs = computed(() => logSource.value === 'annual' ? annualLogs.value : randomLogs.value)
const latestRandomLog = computed(() => randomLogs.value[0])
const latestAnnualLog = computed(() => annualLogs.value[0])
function logPreview(message) {
  const singleLine = String(message || '').replace(/\s+/g, ' ').trim()
  return singleLine.length > 180 ? `${singleLine.slice(0, 180)}…` : singleLine
}
async function refreshLogs() {
  logsRefreshing.value = true
  try {
    if (await loadStatus(true)) logsRefreshedAt.value = new Date().toLocaleTimeString('zh-CN', { hour12: false })
  } finally {
    logsRefreshing.value = false
  }
}
async function openLogs(source = 'random') {
  logSource.value = source
  logSearch.value = ''
  dialog.value = 'logs'
  await refreshLogs()
}
async function loadHistory() {
  if (!accessToken.value) return
  historyBusy.value = true
  try {
    const response = await props.api.post('plugin/SmartMoviePush/secure_history', {
      access_token: accessToken.value,
      period: historyPeriod.value,
      date: historyDate.value,
      status: historyStatus.value,
      search: historySearch.value,
      page: historyPage.value,
      page_size: historyPageSize.value,
      source: historySource.value,
    })
    const body = envelope(response)
    if (body?.locked) { lockLocally(); return }
    if (body?.success === false) { error.value = body?.message || '加载下载记录失败'; return }
    historyView.value = unwrap(response)
    historyPage.value = historyView.value.page || 1
  } catch (err) {
    error.value = err?.message || '加载下载记录失败'
  } finally {
    historyBusy.value = false
  }
}
async function openHistory(source = 'all') {
  historySource.value = source
  historyPeriod.value = 'all'
  historyStatus.value = 'all'
  historyPage.value = 1
  dialog.value = 'history'
  await loadHistory()
}
function openActive(source = 'all') {
  dialogSource.value = source
  dialog.value = 'active'
  loadStatus(true)
}
function openQueue(source = 'all') {
  dialogSource.value = source
  queueSearch.value = ''
  const srcItems = source === 'annual' ? annualQueueItems.value : source === 'non_annual' ? nonAnnualQueueItems.value : (state.value.queue || [])
  const hasPending = srcItems.some(item => Number(item.resource_misses || 0) === 0)
  const hasNoRes = srcItems.some(item => Number(item.resource_misses || 0) > 0)
  queueFilter.value = hasPending ? 'pending' : (hasNoRes ? 'no_resource' : 'all')
  dialog.value = 'queue'
  loadStatus(true)
}
function openNoResource(source = 'all', ageTab = 'all') {
  dialogSource.value = source
  noResourceAgeTab.value = ageTab
  noResourceSubFilter.value = 'all'
  noResourceSearch.value = ''
  noResourceSelected.value = []
  dialog.value = 'no_resource'
  loadStatus(true)
}
async function loadMonthly(refreshLibrary = false) {
  if (!accessToken.value || (!monthlyTaskId.value && !monthlyArchiveKey.value && !monthlyArchiveYear.value)) return
  monthlyBusy.value = true
  try {
    const response = await props.api.post('plugin/SmartMoviePush/secure_monthly', {
      access_token: accessToken.value, task_id: monthlyTaskId.value,
      archive_key: monthlyArchiveKey.value,
      archive_year: monthlyArchiveYear.value, archive_month: monthlyArchiveMonth.value,
      page: monthlyPage.value, search: monthlySearch.value, status: monthlyStatus.value,
      page_size: monthlyPageSize.value, min_score: monthlyMinScore.value,
      release_month: annualReleaseMonth.value, category: annualCategory.value,
      refresh_library: refreshLibrary,
    })
    const body = envelope(response)
    if (body?.locked) { lockLocally(); return }
    if (body?.success === false) { error.value = body?.message || '加载月份名单失败'; return }
    monthlyView.value = unwrap(response)
    monthlyPage.value = monthlyView.value.page || 1
  } catch (err) {
    error.value = err?.message || '加载月份名单失败'
  } finally {
    monthlyBusy.value = false
  }
}
async function openMonthly(task) {
  monthlyTaskId.value = task.id
  monthlyArchiveKey.value = (state.value.monthly_archives || []).some(item => item.scan_key === task.scan_key) ? task.scan_key : ''
  monthlyArchiveYear.value = 0
  monthlyArchiveMonth.value = 0
  monthlyPage.value = 1
  monthlyMinScore.value = Math.max(7, Number(task.min_score || 0))
  monthlySelected.value = []
  monthlySearch.value = ''
  monthlyStatus.value = 'all'
  dialog.value = 'monthly'
  await loadMonthly()
}
async function openMonthlyArchive(archive) {
  monthlyTaskId.value = archive.latest ? '' : archive.tasks?.[0]?.id || ''
  monthlyArchiveKey.value = ''
  monthlyArchiveYear.value = archive.latest ? Number(archive.year) : 0
  monthlyArchiveMonth.value = archive.latest ? Number(archive.month) : 0
  monthlyEditMode.value = !archive.latest && !archive.tasks?.length
  monthlyForm.value = { task_id: archive.tasks?.[0]?.id || '', year: Number(archive.year),
    month: Number(archive.month), min_score: Number(archive.tasks?.[0]?.min_score ?? 7),
    min_votes: Number(archive.tasks?.[0]?.min_votes ?? 50) }
  monthlyView.value = { task: { year: archive.year, month: archive.month }, items: [], counts: {}, total: 0, page: 1 }
  monthlyPage.value = 1
  monthlyMinScore.value = Number(archive.minimum ?? 7)
  annualReleaseMonth.value = 0
  annualCategory.value = 'all'
  monthlySelected.value = []
  monthlySearch.value = ''
  monthlyStatus.value = 'all'
  dialog.value = 'monthly'
  if (archive.latest || archive.tasks?.length) await loadMonthly()
}
async function downloadMonthlySelected() {
  if (!monthlySelected.value.length) return
  const selections = monthlySelected.value.map(tmdb_id => ({ tmdb_id }))
  await runAction('monthly_batch_download', {
    year: monthlyArchiveYear.value, month: monthlyArchiveMonth.value, selections,
  })
  if (!error.value) monthlySelected.value = []
  await Promise.all([loadMonthly(), loadStatus(true)])
}
function editMonthly(task) {
  monthlyForm.value = { task_id: task.id, year: task.year, month: task.month, min_score: task.min_score,
    min_votes: task.min_votes ?? 50 }
  monthlyEditMode.value = true
}
function resetMonthlyForm() {
  monthlyForm.value = { task_id: '', year: new Date().getFullYear(), month: 0, min_score: 7, min_votes: 50 }
}
async function saveMonthly() {
  const form = { ...monthlyForm.value }
  await runAction('monthly_save', form)
  if (!error.value) {
    monthlyEditMode.value = false
    const task = (state.value.monthly_tasks || []).find(item => Number(item.year) === Number(form.year) && Number(item.month) === Number(form.month))
    if (task) monthlyTaskId.value = task.id
    await loadMonthly()
  }
}
let monthlySearchTimer
watch(monthlySearch, () => {
  window.clearTimeout(monthlySearchTimer)
  if (dialog.value === 'monthly') {
    monthlyPage.value = 1
    monthlySearchTimer = window.setTimeout(loadMonthly, 300)
  }
})
watch(monthlyStatus, () => {
  if (dialog.value === 'monthly') { monthlyPage.value = 1; loadMonthly() }
})
watch([annualReleaseMonth, annualCategory], () => {
  if (dialog.value === 'monthly' && Number(monthlyArchiveMonth.value) === 0 && monthlyArchiveYear.value) {
    monthlyPage.value = 1
    loadMonthly()
  }
})
let historySearchTimer
watch(historySearch, () => {
  window.clearTimeout(historySearchTimer)
  if (dialog.value === 'history') {
    historyPage.value = 1
    historySearchTimer = window.setTimeout(loadHistory, 300)
  }
})
watch([historyPeriod, historyDate, historyStatus, historyPageSize], () => {
  if (historyPeriod.value === 'date' && !historyDate.value) {
    historyDate.value = historyView.value.dates?.[0] || ''
    if (!historyDate.value) return
  }
  if (dialog.value === 'history') { historyPage.value = 1; loadHistory() }
})
const yiyiLibCategory = ref('all')
const yiyiLibSearch = ref('')
const yiyiLibSort = ref('release_desc')
const yiyiLibPage = ref(1)
const yiyiLibPageSize = ref(100)
const yiyiLibBusy = ref(false)
const yiyiLibView = ref({ items: [], total: 0, page: 1, page_size: 100, pages: 1, summary: {} })
const yiyiLibHeaders = [
  { title: '电影名称', key: 'title', sortable: false },
  { title: '分类', key: 'category', sortable: false, width: 110 },
  { title: '上映日期', key: 'release_date', sortable: false, width: 125 },
  { title: '文件大小', key: 'size_bytes', sortable: false, width: 115 },
]
function formatFileSizeBytes(bytes) {
  const b = Number(bytes || 0)
  if (!b) return '-'
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  let i = 0, v = b
  while (v >= 1024 && i < units.length - 1) { v /= 1024; i++ }
  return `${v.toFixed(i >= 3 ? 2 : 1)} ${units[i]}`
}
async function loadYiyiLibrary(resetPage = false) {
  if (!accessToken.value) return
  if (resetPage) yiyiLibPage.value = 1
  yiyiLibBusy.value = true
  try {
    const response = await props.api.post('plugin/SmartMoviePush/ui_action', {
      action: 'yiyi_library_query',
      access_token: accessToken.value,
      category: yiyiLibCategory.value || 'all',
      search: yiyiLibSearch.value || '',
      sort: yiyiLibSort.value || 'release_desc',
      page: yiyiLibPage.value,
      page_size: yiyiLibPageSize.value,
    })
    const body = envelope(response)
    if (body?.success && body?.data) yiyiLibView.value = body.data
  } finally {
    yiyiLibBusy.value = false
  }
}
function openYiyiLibrary() {
  dialog.value = 'yiyi_library'
  loadYiyiLibrary(true)
}
let yiyiSearchTimer = 0
function onYiyiSearchInput() {
  window.clearTimeout(yiyiSearchTimer)
  yiyiSearchTimer = window.setTimeout(() => loadYiyiLibrary(true), 250)
}
function changeYiyiLibPage(delta) {
  const next = Math.max(1, Math.min(yiyiLibView.value.pages || 1, yiyiLibPage.value + delta))
  if (next === yiyiLibPage.value) return
  yiyiLibPage.value = next
  loadYiyiLibrary(false)
}
async function requeueUnimported(recordUid = '') {
  await runAction('requeue_unimported', { record_uid: recordUid || '' })
  await loadHistory()
}
async function changeHistoryPage(delta) {
  historyPage.value += delta
  await loadHistory()
}
const state = ref({
  summary: {}, queue: [], no_resource: [], resource_recheck: {}, history: [], suppressed: [], logs: [],
  monthly_tasks: [], monthly_archives: [],
  telegram: { enabled: false, source: '', admins_override: '', chat_id_override: '', sources: [] },
  disk_guard: { enabled: false, active: false, free_gb: 0, threshold_gb: 300, recover_gb: 350, waiting: [] },
})
const telegramForm = ref({ telegram_enabled: false, source: '', admins_override: '', chat_id_override: '' })
const diskForm = ref({ disk_guard_enabled: false, disk_guard_path: '/home', disk_guard_threshold_gb: 300, disk_guard_recover_gb: 350 })
const pushForm = ref({ limit: 25, test_limit: 5, max_active_downloads: 10, max_searches: 25, push_interval_minutes: 60, pt_daily_limit: 750, min_seeders: 10, site_ids: [], excluded_countries: ['印度'], queue_pause_threshold: 100, min_score: 6, min_votes: 100 })
const controlForm = ref({ enabled: false, auto_push: false, auto_download: false, random_download_enabled: false, push_interval_minutes: 60 })
const annualDispatchForm = ref({ annual_dispatch_count: 5, annual_max_active_downloads: 5 })
const intervalItems = [30, 60, 120, 180, 240, 300].map(value => ({ title: `${value} 分钟`, value }))
const downloadModeItems = [
  { title: '自动下载', value: true },
  { title: '手动确认', value: false },
]

const unwrap = response => response?.data?.data ?? response?.data ?? response
const envelope = response => (response?.success !== undefined ? response : (response?.data ?? response))

function applyState(data, syncForms = true) {
  if (!data) return
  state.value = data
  if (!syncForms) return
  telegramForm.value = {
    telegram_enabled: Boolean(data.telegram?.enabled),
    source: data.telegram?.source || '',
    admins_override: data.telegram?.admins_override || '',
    chat_id_override: data.telegram?.chat_id_override || '',
  }
  diskForm.value = {
    disk_guard_enabled: Boolean(data.disk_guard?.enabled),
    disk_guard_path: data.disk_guard?.path || '/home',
    disk_guard_threshold_gb: data.disk_guard?.threshold_gb || 300,
    disk_guard_recover_gb: data.disk_guard?.recover_gb || 350,
  }
  pushForm.value = {
    test_limit: data.summary?.test_limit || 5,
    max_active_downloads: data.summary?.max_active_downloads || 10,
    max_searches: data.summary?.max_searches || 25,
    pt_daily_limit: data.summary?.pt_daily_limit ?? 750,
    min_seeders: data.summary?.min_seeders ?? 10,
    site_ids: data.summary?.site_ids || [],
    excluded_countries: Array.isArray(data.summary?.excluded_countries) ? data.summary.excluded_countries : ['印度'],
    queue_pause_threshold: data.summary?.queue_pause_threshold ?? 100,
    min_score: data.summary?.min_score ?? 6,
    min_votes: data.summary?.min_votes ?? 100,
  }
  controlForm.value = {
    enabled: Boolean(data.summary?.enabled),
    auto_push: Boolean(data.summary?.auto_push),
    auto_download: Boolean(data.summary?.auto_download),
    random_download_enabled: Boolean(data.summary?.random_download_enabled),
    push_interval_minutes: data.summary?.push_interval_minutes || 60,
  }
  annualDispatchForm.value = {
    annual_dispatch_count: data.summary?.annual_dispatch_count || 5,
    annual_max_active_downloads: data.summary?.annual_max_active_downloads || 5,
  }
}

async function loadStatus(silent = false) {
  if (!accessToken.value) return
  if (!silent) loading.value = true
  if (!silent) error.value = ''
  try {
    const response = await props.api.post('plugin/SmartMoviePush/secure_status', { access_token: accessToken.value })
    const body = envelope(response)
    if (body?.locked || body?.success === false) {
      lockLocally()
      return false
    }
    applyState(unwrap(response), !silent)
    return true
  } catch (err) {
    error.value = err?.message || '加载失败'
    return false
  } finally {
    if (!silent) loading.value = false
  }
}

async function runAction(action, extra = {}) {
  loading.value = true
  error.value = ''
  message.value = ''
  try {
    const response = await props.api.post('plugin/SmartMoviePush/ui_action', { action, ...extra, access_token: accessToken.value })
    const body = envelope(response)
    if (body?.locked) { lockLocally(); return }
    if (body?.success === false) error.value = body?.message || '操作失败'
    else message.value = body?.message || '操作完成'
    applyState(body?.data)
  } catch (err) {
    error.value = err?.message || '操作失败'
  } finally {
    loading.value = false
  }
}

const catalogBusy = ref(false)
const catalogItems = ref([])
const catalogTotal = ref(0)
const catalogPage = ref(1)
const catalogPageSize = ref(112)
const catalogStats = ref({ total: 0, in_emby: 0, not_in_emby: 0, no_resource: 0, db_size_mb: 0 })
const catalogSync = ref({ running: false, phase: '', percent: 0, message: '', upserted: 0, done_years: 0, total_years: 0 })
const catalogCountries = ref([{ title: '全部国家/地区', value: 'ALL' }])
const catalogGenres = ref([{ title: '全部类型', value: 'all' }])
const catalogSelected = ref([])
const catalogDetail = ref(null)
const catalogRefreshYears = ref(2)
const catalogSyncForm = ref({ min_score: 6, min_votes: 20, start_year: '1950', end_year: '' })
const catalogFilter = ref({
  year: '',
  country: 'ALL',
  genre: 'all',
  min_score: '',
  emby_filter: 'all',
  sort_by: 'votes_desc',
  search: '',
})
const catalogSortOptions = [
  { title: '豆瓣评价人数（热度优先）', value: 'votes_desc' },
  { title: '豆瓣评分从高到低', value: 'score_desc' },
  { title: '年份从新到旧', value: 'year_desc' },
  { title: '年份从旧到新', value: 'year_asc' },
  { title: '最近更新优先', value: 'updated_desc' },
]
const catalogEmbyOptions = [
  { title: '全部状态', value: 'all' },
  { title: '仅看未入库', value: 'not_in_emby' },
  { title: '仅看已入库', value: 'in_emby' },
  { title: '仅看无资源', value: 'no_resource' },
]
let catalogSyncTimer = 0
let catalogSearchTimer = 0

function catalogPosterUrl(path) {
  if (!path) return ''
  if (/^https?:\/\//i.test(path)) {
    if (path.includes('doubanio.com')) {
      return `/api/v1/plugin/SmartMoviePush/poster?url=${encodeURIComponent(path)}`
    }
    return path
  }
  const domain = summary.value?.tmdb_image_domain || 'image.tmdb.org'
  return `https://${domain}/t/p/w342${path}`
}

async function loadCatalog(resetPage = false) {
  if (!accessToken.value) return
  if (resetPage) catalogPage.value = 1
  catalogBusy.value = true
  try {
    const response = await props.api.post('plugin/SmartMoviePush/ui_action', {
      action: 'catalog_query',
      access_token: accessToken.value,
      year: catalogFilter.value.year ? Number(catalogFilter.value.year) : null,
      country: catalogFilter.value.country || 'ALL',
      genre: catalogFilter.value.genre || 'all',
      min_score: catalogFilter.value.min_score !== '' && catalogFilter.value.min_score !== null ? Number(catalogFilter.value.min_score) : null,
      emby_filter: catalogFilter.value.emby_filter || 'all',
      sort_by: catalogFilter.value.sort_by || 'score_desc',
      search: catalogFilter.value.search || '',
      page: catalogPage.value,
      page_size: catalogPageSize.value,
    })
    const body = envelope(response)
    if (body?.success === false) {
      error.value = body.message || '加载电影片库失败'
      return
    }
    const d = body?.data || unwrap(response) || {}
    catalogItems.value = d.items || []
    catalogTotal.value = Number(d.total || 0)
    if (d.stats) catalogStats.value = d.stats
    if (d.sync_state) catalogSync.value = d.sync_state
    if (d.countries?.length) catalogCountries.value = d.countries
    if (d.genres?.length) catalogGenres.value = d.genres
    if (catalogSync.value.running) ensureCatalogPoll()
  } catch (err) {
    error.value = err?.message || '加载电影片库失败'
  } finally {
    catalogBusy.value = false
  }
}

function ensureCatalogPoll() {
  if (catalogSyncTimer) return
  catalogSyncTimer = window.setInterval(async () => {
    if (!accessToken.value || (activePage.value !== 'catalog' && !catalogWallOpen.value)) {
      window.clearInterval(catalogSyncTimer)
      catalogSyncTimer = 0
      return
    }
    try {
      const response = await props.api.post('plugin/SmartMoviePush/ui_action', {
        action: 'catalog_sync_status',
        access_token: accessToken.value,
      })
      const d = envelope(response)?.data || {}
      if (d.stats) catalogStats.value = d.stats
      if (d.sync_state) catalogSync.value = d.sync_state
      if (!catalogSync.value.running) {
        window.clearInterval(catalogSyncTimer)
        catalogSyncTimer = 0
        await loadCatalog(false)
      }
    } catch {}
  }, 3000)
}

const catalogBusyAction = ref('')
const catalogWallBodyRef = ref(null)
const catalogMobileFiltersOpen = ref(false)
const isQuickSyncRunning = computed(() =>
  catalogBusyAction.value === 'quick' || (Boolean(catalogSync.value?.running) && catalogSync.value?.params?.mode === 'quick')
)
function formatShanghaiDateLines(raw) {
  const s = String(raw || '').trim()
  if (!s) return { date: '-', time: '' }
  try {
    // 若无时区偏移，按东八区（上海）直接解析；若带时区则转 Asia/Shanghai
    const hasTz = /[zZ]|[+-]\d{2}:?\d{2}$/.test(s)
    const d = new Date(hasTz ? s : s.replace(' ', 'T') + '+08:00')
    if (!Number.isNaN(d.getTime())) {
      const parts = new Intl.DateTimeFormat('zh-CN', {
        timeZone: 'Asia/Shanghai',
        year: 'numeric',
        month: '2-digit',
        day: '2-digit',
        hour: '2-digit',
        minute: '2-digit',
        second: '2-digit',
        hour12: false,
      }).formatToParts(d)
      const g = (t) => (parts.find(p => p.type === t)?.value || '00')
      return {
        date: `${g('year')}.${g('month')}.${g('day')}`,
        time: `${g('hour')}:${g('minute')}:${g('second')}`,
      }
    }
  } catch {}
  const m = s.match(/(\d{4})[-./](\d{2})[-./](\d{2})[T\s](\d{2}:\d{2}:\d{2})/)
  if (m) return { date: `${m[1]}.${m[2]}.${m[3]}`, time: m[4] }
  return { date: s, time: '' }
}

function formatVotesShort(n) {
  const v = Number(n || 0)
  if (!Number.isFinite(v) || v <= 0) return '0'
  if (v < 100) return String(Math.floor(v))
  if (v < 1000) return `${Math.floor(v / 100) * 100}+`
  if (v < 10000) return `${Math.floor(v / 1000) * 1000}+`
  return `${Math.floor(v / 10000)}w+`
}

const isRecentSyncRunning = computed(() =>
  catalogBusyAction.value === 'recent' || (Boolean(catalogSync.value?.running) && catalogSync.value?.params?.mode === 'recent')
)

const isYearsSyncRunning = computed(() =>
  catalogBusyAction.value === 'years' || (Boolean(catalogSync.value?.running) && catalogSync.value?.params?.mode === 'years')
)

const annualChartForm = ref({
  year_from: new Date().getFullYear() - 1,
  year_to: new Date().getFullYear() - 1,
  top_n: 50,
  sort: 'score_desc',
  min_votes: 5000,
  unowned_only: false,
  country: 'ALL',
  genre: 'all',
  apply_excluded_countries: true,
})
const annualChartYears = ref([])
const annualChartTotal = ref(0)
const annualChartBusy = ref(false)
const annualChartSelected = ref([])

function isItemSelectable(item) {
  if (!item || item.in_emby) return false
  return item.live_status !== 'downloading' && item.live_status !== 'queued'
}

function liveStatusLabel(item) {
  const st = item?.live_status
  if (st === 'downloading') return '下载中'
  if (st === 'queued') return '排队中'
  if (st === 'no_resource') return '无资源'
  if (st === 'suppressed') return '不再推'
  return ''
}

async function loadAnnualCharts() {
  if (!accessToken.value) return
  annualChartBusy.value = true
  error.value = ''
  try {
    const response = await props.api.post('plugin/SmartMoviePush/ui_action', {
      action: 'catalog_annual_charts',
      access_token: accessToken.value,
      year_from: Number(annualChartForm.value.year_from || 2025),
      year_to: Number(annualChartForm.value.year_to || annualChartForm.value.year_from || 2025),
      top_n: Number(annualChartForm.value.top_n || 20),
      sort: annualChartForm.value.sort || 'score_desc',
      min_votes: Number(annualChartForm.value.min_votes || 0),
      unowned_only: Boolean(annualChartForm.value.unowned_only),
      country: annualChartForm.value.country || 'ALL',
      genre: annualChartForm.value.genre || 'all',
      apply_excluded_countries: Boolean(annualChartForm.value.apply_excluded_countries),
    })
    const body = envelope(response)
    if (body?.success === false) {
      error.value = body.message || '加载豆瓣年度榜单失败'
      return
    }
    const d = body?.data || {}
    annualChartYears.value = d.years || []
    annualChartTotal.value = Number(d.total_items || 0)
    if (Array.isArray(d.countries) && d.countries.length) catalogCountries.value = d.countries
    if (Array.isArray(d.genres) && d.genres.length) catalogGenres.value = d.genres
  } finally {
    annualChartBusy.value = false
  }
}

function toggleAnnualChartSelect(did) {
  const id = String(did || '')
  if (!id) return
  if (annualChartSelected.value.includes(id)) {
    annualChartSelected.value = annualChartSelected.value.filter(x => x !== id)
  } else {
    annualChartSelected.value = [...annualChartSelected.value, id]
  }
}

function selectAllAnnualChartUnowned() {
  const ids = []
  for (const grp of annualChartYears.value) {
    for (const it of (grp.items || [])) {
      if (isItemSelectable(it) && it.douban_id) ids.push(String(it.douban_id))
    }
  }
  annualChartSelected.value = Array.from(new Set([...annualChartSelected.value, ...ids]))
}

async function queueAnnualChartMovies(priority = false) {
  if (!annualChartSelected.value.length) return
  await queueCatalogMovies([...annualChartSelected.value], priority)
  annualChartSelected.value = []
}

async function startCatalogRecentYears() {
  catalogBusyAction.value = 'recent'
  error.value = ''
  try {
    const years = Math.max(1, minYearsClamp(catalogRefreshYears.value))
    catalogRefreshYears.value = years
    const response = await props.api.post('plugin/SmartMoviePush/ui_action', {
      action: 'catalog_refresh_years',
      access_token: accessToken.value,
      years,
    })
    const body = envelope(response)
    if (body?.success === false) {
      error.value = body.message || '启动近几年更新失败'
      return
    }
    if (body?.data) catalogSync.value = body.data
    message.value = body?.message || `已启动近 ${years} 年豆瓣片库更新与补漏`
    ensureCatalogPoll()
  } catch (err) {
    error.value = err?.message || '启动近几年更新失败'
  } finally {
    if (catalogBusyAction.value === 'recent') catalogBusyAction.value = ''
  }
}

function minYearsClamp(v) {
  const n = Number(v || 2)
  return Number.isFinite(n) ? Math.min(80, Math.max(1, Math.floor(n))) : 2
}

const _unusedYearsGuard = computed(() =>
  catalogBusyAction.value === 'years' || (Boolean(catalogSync.value?.running) && catalogSync.value?.params?.mode !== 'quick')
)

async function goCatalogPage(nextPage) {
  const maxPage = Math.max(1, Math.ceil(catalogTotal.value / catalogPageSize.value))
  const target = Math.max(1, Math.min(maxPage, Number(nextPage || 1)))
  if (target === catalogPage.value) return
  catalogPage.value = target
  // 先清空旧页图片 DOM，立即释放浏览器 HTTP 并发连接（避免被未加载完的海报阻塞翻页）
  catalogItems.value = []
  const el = catalogWallBodyRef.value?.$el || catalogWallBodyRef.value
  if (el) el.scrollTop = 0
  await loadCatalog(false)
}

async function startCatalogSync() {
  catalogBusyAction.value = 'years'
  error.value = ''
  try {
    const response = await props.api.post('plugin/SmartMoviePush/ui_action', {
      action: 'catalog_sync_start',
      access_token: accessToken.value,
      min_score: catalogSyncForm.value.min_score,
      min_votes: catalogSyncForm.value.min_votes,
      start_year: catalogSyncForm.value.start_year,
      end_year: catalogSyncForm.value.end_year,
    })
    const body = envelope(response)
    if (body?.success === false) {
      error.value = body.message || '启动拉取失败'
      return
    }
    if (body?.data) catalogSync.value = body.data
    message.value = body?.message || '已启动片库拉取任务'
    ensureCatalogPoll()
  } catch (err) {
    error.value = err?.message || '启动拉取失败'
  } finally {
    if (catalogBusyAction.value === 'years') catalogBusyAction.value = ''
  }
}

async function startCatalogRecentRefresh() {
  catalogBusyAction.value = 'quick'
  error.value = ''
  try {
    const years = Math.max(1, Math.min(Number(catalogRefreshYears.value || 5), 80))
    catalogRefreshYears.value = years
    const response = await props.api.post('plugin/SmartMoviePush/ui_action', {
      action: 'catalog_refresh_recent',
      access_token: accessToken.value,
      years,
    })
    const body = envelope(response)
    if (body?.success === false) {
      error.value = body.message || '启动刷新失败'
      return
    }
    if (body?.data) catalogSync.value = body.data
    message.value = body?.message || `已启动近 ${years} 年片库刷新`
    ensureCatalogPoll()
  } catch (err) {
    error.value = err?.message || '启动刷新失败'
  } finally {
    if (catalogBusyAction.value === 'quick') catalogBusyAction.value = ''
  }
}

async function cancelCatalogSync() {
  catalogBusyAction.value = 'cancel'
  try {
    const response = await props.api.post('plugin/SmartMoviePush/ui_action', {
      action: 'catalog_sync_cancel',
      access_token: accessToken.value,
    })
    const body = envelope(response)
    if (body?.data) catalogSync.value = body.data
    message.value = body?.message || '已请求取消拉取任务'
  } finally {
    if (catalogBusyAction.value === 'cancel') catalogBusyAction.value = ''
  }
}

async function syncCatalogEmby() {
  catalogBusyAction.value = 'sync_emby'
  error.value = ''
  try {
    const response = await props.api.post('plugin/SmartMoviePush/ui_action', {
      action: 'catalog_sync_emby',
      access_token: accessToken.value,
    })
    const body = envelope(response)
    if (body?.success === false) {
      error.value = body.message || '核对媒体库失败'
      return
    }
    message.value = body?.message || '媒体库同步完成'
    await loadCatalog(false)
  } finally {
    if (catalogBusyAction.value === 'sync_emby') catalogBusyAction.value = ''
  }
}

async function backupCatalogDb() {
  catalogBusyAction.value = 'backup'
  error.value = ''
  try {
    const response = await props.api.post('plugin/SmartMoviePush/ui_action', {
      action: 'catalog_backup',
      access_token: accessToken.value,
    })
    const body = envelope(response)
    if (body?.success === false) {
      error.value = body.message || '备份失败'
      return
    }
    if (body?.data?.stats) catalogStats.value = body.data.stats
    message.value = body?.message || '数据库备份成功'
  } finally {
    if (catalogBusyAction.value === 'backup') catalogBusyAction.value = ''
  }
}

function toggleCatalogSelect(item) {
  if (item.in_emby) return
  const id = Number(item.douban_id)
  const idx = catalogSelected.value.indexOf(id)
  if (idx >= 0) catalogSelected.value.splice(idx, 1)
  else catalogSelected.value.push(id)
}

function selectCatalogPageUnowned() {
  const ids = catalogItems.value.filter(i => isItemSelectable(i)).map(i => String(i.douban_id || i.tmdb_id))
  catalogSelected.value = Array.from(new Set([...catalogSelected.value, ...ids]))
}

async function queueCatalogMovies(ids, priority = false) {
  if (!ids?.length) return
  loading.value = true
  error.value = ''
  try {
    const response = await props.api.post('plugin/SmartMoviePush/ui_action', {
      action: 'catalog_queue_movies',
      access_token: accessToken.value,
      douban_ids: ids.map(String),
      priority: Boolean(priority),
    })
    const body = envelope(response)
    if (body?.success === false) {
      error.value = body.message || '加入下载队列失败'
      return
    }
    message.value = body?.message || '已加入下载队列'
    catalogSelected.value = catalogSelected.value.filter(id => !ids.includes(id))
    await loadStatus(true)
  } finally {
    loading.value = false
  }
}

async function suppressCatalogMovie(item) {
  loading.value = true
  try {
    const response = await props.api.post('plugin/SmartMoviePush/ui_action', {
      action: 'catalog_suppress_movie',
      access_token: accessToken.value,
      douban_id: item.douban_id || '',
      tmdb_id: item.douban_id || '',
      title: item.title || item.original_title,
    })
    const body = envelope(response)
    message.value = body?.message || '已加入不再推送'
    catalogDetailOpen.value = false
    await loadCatalog(false)
    await loadStatus(true)
  } finally {
    loading.value = false
  }
}

const DEFAULT_BUCKET_RULES = [
  { key: 'new', label: '新片热门', enabled: true, count: 4, min_score: 4.5, min_votes: 100, desc: '近1年热映/新片优先（支持低分高热度大片）' },
  { key: 'recent', label: '近期口碑', enabled: true, count: 4, min_score: 5.0, min_votes: 100, desc: '近1~5年豆瓣口碑佳作' },
  { key: 'classic', label: '经典热门', enabled: true, count: 12, min_score: 6.0, min_votes: 500, desc: '5年以上经典高热度大片（如变形金刚）' },
  { key: 'random', label: '随机发现', enabled: true, count: 5, min_score: 4.5, min_votes: 100, desc: '全库随机探索挖掘漏网好片' },
]
const bucketRulesDialog = ref(false)
const bucketRulesForm = ref(DEFAULT_BUCKET_RULES.map(r => ({ ...r })))
const dragBucketIdx = ref(-1)
const dragHandleIdx = ref(-1)

const maxRoundBudget = computed(() => Math.max(1, Number(pushForm.value?.max_searches || state.value?.settings?.max_searches || 25)))

const bucketFormTotal = computed(() =>
  bucketRulesForm.value.reduce((acc, r) => acc + (r.enabled ? Math.max(0, Number(r.count || 0)) : 0), 0)
)

const activeBucketSummary = computed(() => {
  const savedRules = state.value?.summary?.bucket_rules || state.value?.settings?.bucket_rules
  const rules = Array.isArray(savedRules) && savedRules.length
    ? savedRules
    : DEFAULT_BUCKET_RULES
  const active = rules.filter(r => r.enabled !== false && Number(r.count || 0) > 0)
  if (!active.length) return '未启用分组'
  const total = active.reduce((s, r) => s + Number(r.count || 0), 0)
  return `${active.map(r => `${r.label.slice(0, 2)}${r.count}`).join(' · ')} ｜ ${total}/${maxRoundBudget.value}部`
})

function autoAllocateBucketRules() {
  const limit = maxRoundBudget.value
  const enabledIdx = bucketRulesForm.value.map((r, i) => (r.enabled ? i : -1)).filter(i => i >= 0)
  if (!enabledIdx.length) return
  const weights = { new: 0.24, recent: 0.28, classic: 0.28, random: 0.20 }
  const totalW = enabledIdx.reduce((s, i) => s + (weights[bucketRulesForm.value[i].key] || 0.25), 0)
  let assigned = 0
  const next = bucketRulesForm.value.map(r => ({ ...r }))
  enabledIdx.forEach((idx, pos) => {
    if (pos === enabledIdx.length - 1) {
      next[idx].count = Math.max(0, limit - assigned)
    } else {
      const w = (weights[next[idx].key] || 0.25) / totalW
      const c = Math.max(0, Math.round(limit * w))
      next[idx].count = Math.min(c, Math.max(0, limit - assigned))
      assigned += next[idx].count
    }
  })
  bucketRulesForm.value = next
}

const catalogPruneForm = ref({
  min_score: '',
  min_votes: '',
  keep_in_emby: true,
})

async function pruneCatalogMovies() {
  const ms = catalogPruneForm.value.min_score
  const mv = catalogPruneForm.value.min_votes
  if ((ms === '' || ms === null) && (mv === '' || mv === null)) {
    error.value = '请至少填写「删除低于豆瓣分」或「删除低于评价人数」中的一项'
    return
  }
  const desc = [
    ms !== '' && ms !== null ? `豆瓣分 < ${ms}` : '',
    mv !== '' && mv !== null ? `评价人数 < ${mv}` : '',
  ].filter(Boolean).join(' 或 ')
  if (!window.confirm(`确认清理片库中 ${desc} 的影片（${catalogPruneForm.value.keep_in_emby ? '保留已入库影片' : '包含已入库影片'}）吗？`)) {
    return
  }
  catalogBusyAction.value = 'prune'
  error.value = ''
  try {
    const response = await props.api.post('plugin/SmartMoviePush/ui_action', {
      action: 'catalog_prune',
      access_token: accessToken.value,
      min_score: ms !== '' && ms !== null ? Number(ms) : null,
      min_votes: mv !== '' && mv !== null ? Number(mv) : null,
      keep_in_emby: Boolean(catalogPruneForm.value.keep_in_emby),
    })
    const body = envelope(response)
    if (body?.success === false) {
      error.value = body.message || '清理片库失败'
      return
    }
    message.value = body?.message || '清理完成'
    if (body?.data?.stats) catalogStats.value = body.data.stats
  } finally {
    if (catalogBusyAction.value === 'prune') catalogBusyAction.value = ''
  }
}

async function clearCatalogAll() {
  if (!window.confirm('确认清空整个本地豆瓣电影片库吗？清空后不会影响 Emby 已入库影片，可随时重新按新门槛拉取。')) {
    return
  }
  catalogBusyAction.value = 'clear'
  error.value = ''
  try {
    const response = await props.api.post('plugin/SmartMoviePush/ui_action', {
      action: 'catalog_clear',
      access_token: accessToken.value,
    })
    const body = envelope(response)
    if (body?.success === false) {
      error.value = body.message || '清空片库失败'
      return
    }
    message.value = body?.message || '已清空豆瓣片库'
    if (body?.data?.stats) catalogStats.value = body.data.stats
    catalogItems.value = []
    catalogTotal.value = 0
  } finally {
    if (catalogBusyAction.value === 'clear') catalogBusyAction.value = ''
  }
}

function openBucketRulesDialog() {
  const savedRules = state.value?.summary?.bucket_rules || state.value?.settings?.bucket_rules
  const current = Array.isArray(savedRules) && savedRules.length
    ? savedRules
    : DEFAULT_BUCKET_RULES
  bucketRulesForm.value = current.map(r => ({ ...r }))
  bucketRulesDialog.value = true
}

function moveBucketRule(idx, delta) {
  const target = idx + delta
  if (target < 0 || target >= bucketRulesForm.value.length) return
  const arr = [...bucketRulesForm.value]
  const [moved] = arr.splice(idx, 1)
  arr.splice(target, 0, moved)
  bucketRulesForm.value = arr
}

function onBucketDragStart(idx) {
  dragBucketIdx.value = idx
}

function onBucketDrop(targetIdx) {
  const fromIdx = dragBucketIdx.value
  dragBucketIdx.value = -1
  if (fromIdx < 0 || fromIdx === targetIdx) return
  const arr = [...bucketRulesForm.value]
  const [moved] = arr.splice(fromIdx, 1)
  arr.splice(targetIdx, 0, moved)
  bucketRulesForm.value = arr
}

function resetDefaultBucketRules() {
  bucketRulesForm.value = DEFAULT_BUCKET_RULES.map(r => ({ ...r }))
}

async function saveBucketRules() {
  if (bucketFormTotal.value > maxRoundBudget.value) {
    error.value = `各分组分配合计 ${bucketFormTotal.value} 部，不能超过每轮搜索/推送上限（${maxRoundBudget.value} 部）`
    return
  }
  loading.value = true
  error.value = ''
  try {
    const response = await props.api.post('plugin/SmartMoviePush/ui_config', {
      bucket_rules: bucketRulesForm.value.map(r => ({
        key: r.key,
        label: r.label,
        enabled: Boolean(r.enabled),
        count: Math.max(0, Number(r.count || 0)),
        min_score: Math.max(0, Math.min(10, Number(r.min_score || 0))),
        min_votes: Math.max(0, Number(r.min_votes || 0)),
      })),
      access_token: accessToken.value,
    })
    const body = envelope(response)
    if (body?.success === false) {
      error.value = body.message || '保存分组规则失败'
      return
    }
    message.value = '选片分组与排序规则已保存'
    bucketRulesDialog.value = false
    await loadStatus(true)
  } finally {
    loading.value = false
  }
}

function openCatalogDetail(item) {
  catalogDetail.value = item
  catalogDetailOpen.value = true
}

function onCatalogSearchInput() {
  window.clearTimeout(catalogSearchTimer)
  catalogSearchTimer = window.setTimeout(() => loadCatalog(true), 350)
}

const catalogWallOpen = ref(false)
const catalogDetailOpen = ref(false)
function openCatalogWall() {
  catalogWallOpen.value = true
  loadCatalog(false)
}
watch(activePage, val => {
  if (val === 'catalog' && accessReady.value) {
    loadCatalog(false)
  }
})

const upgradeBusy = ref(false)
const upgradeInstalling = ref(false)
const upgradeInfo = ref(null)
const upgradeError = ref('')

async function checkPluginUpdate() {
  upgradeBusy.value = true
  upgradeError.value = ''
  try {
    const response = await props.api.post('plugin/SmartMoviePush/ui_action', {
      action: 'check_update',
      access_token: accessToken.value,
    })
    const body = envelope(response)
    if (body?.success === false) {
      upgradeError.value = body.message || '检查更新失败'
      return
    }
    upgradeInfo.value = body?.data || unwrap(response) || null
  } catch (err) {
    upgradeError.value = err?.message || '检查更新失败'
  } finally {
    upgradeBusy.value = false
  }
}

async function openUpgradeDialog() {
  dialog.value = 'upgrade'
  await checkPluginUpdate()
}

async function runUpgradePlugin() {
  upgradeInstalling.value = true
  upgradeError.value = ''
  try {
    const response = await props.api.post('plugin/SmartMoviePush/ui_action', {
      action: 'upgrade_plugin',
      access_token: accessToken.value,
    })
    const body = envelope(response)
    if (body?.success === false) {
      upgradeError.value = body.message || '升级失败'
      return
    }
    message.value = body?.message || '已升级到 GitHub 最新版，请按 Ctrl+Shift+R 刷新页面'
    dialog.value = ''
    await loadStatus(true)
  } catch (err) {
    upgradeError.value = err?.message || '升级失败'
  } finally {
    upgradeInstalling.value = false
  }
}

async function saveTelegram() {
  loading.value = true
  error.value = ''
  message.value = ''
  try {
    const response = await props.api.post('plugin/SmartMoviePush/ui_config', { ...telegramForm.value, access_token: accessToken.value })
    const body = envelope(response)
    if (body?.locked) { lockLocally(); return }
    if (body?.success === false) { error.value = body?.message || '保存失败'; return }
    if (body?.warning) error.value = body?.message || body.warning
    else message.value = body?.message || 'Telegram 设置已保存'
    applyState(body?.data)
  } catch (err) {
    error.value = err?.message || '保存失败'
  } finally {
    loading.value = false
  }
}

async function saveControlSettings(extra = {}) {
  Object.assign(controlForm.value, extra)
  loading.value = true
  error.value = ''
  message.value = ''
  try {
    const response = await props.api.post('plugin/SmartMoviePush/ui_config', { ...extra, access_token: accessToken.value })
    const body = envelope(response)
    if (body?.locked) { lockLocally(); return }
    if (body?.success === false) { error.value = body?.message || '保存失败'; return }
    message.value = body?.message || '控制设置已保存'
    applyState(body?.data)
  } catch (err) {
    error.value = err?.message || '保存失败'
  } finally {
    loading.value = false
  }
}

async function saveDiskGuard() {
  loading.value = true
  error.value = ''
  message.value = ''
  try {
    const response = await props.api.post('plugin/SmartMoviePush/ui_config', { ...diskForm.value, access_token: accessToken.value })
    const body = envelope(response)
    if (body?.locked) { lockLocally(); return }
    if (body?.success === false) { error.value = body?.message || '保存失败'; return }
    message.value = body?.message || '硬盘保护设置已保存'
    applyState(body?.data)
  } catch (err) {
    error.value = err?.message || '保存失败'
  } finally {
    loading.value = false
  }
}

async function savePushSettings() {
  loading.value = true
  error.value = ''
  message.value = ''
  try {
    const response = await props.api.post('plugin/SmartMoviePush/ui_config', { ...pushForm.value, access_token: accessToken.value })
    const body = envelope(response)
    if (body?.locked) { lockLocally(); return }
    if (body?.success === false) { error.value = body?.message || '保存失败'; return }
    message.value = body?.message || '推送与下载设置已保存'
    applyState(body?.data)
  } catch (err) {
    error.value = err?.message || '保存失败'
  } finally {
    loading.value = false
  }
}

async function saveAnnualDispatchSettings() {
  loading.value = true
  error.value = ''
  message.value = ''
  try {
    const response = await props.api.post('plugin/SmartMoviePush/ui_config', { ...annualDispatchForm.value, access_token: accessToken.value })
    const body = envelope(response)
    if (body?.locked) { lockLocally(); return }
    if (body?.success === false) { error.value = body?.message || '保存失败'; return }
    message.value = '年度推送设置已保存'
    applyState(body?.data)
  } catch (err) {
    error.value = err?.message || '保存失败'
  } finally {
    loading.value = false
  }
}

async function triggerAnnualDispatch(action) {
  await saveAnnualDispatchSettings()
  if (!error.value) await runAction(action)
}

const summary = computed(() => state.value.summary || {})
const annualActiveItems = computed(() => (summary.value.active_download_items || []).filter(item => item.source === 'annual'))
const nonAnnualActiveItems = computed(() => (summary.value.active_download_items || []).filter(item => item.source !== 'annual'))
const annualQueueItems = computed(() => (state.value.queue || []).filter(item => item.source === 'annual'))
const nonAnnualQueueItems = computed(() => (state.value.queue || []).filter(item => item.source !== 'annual'))
const visibleActiveItems = computed(() => dialogSource.value === 'annual' ? annualActiveItems.value : dialogSource.value === 'non_annual' ? nonAnnualActiveItems.value : (summary.value.active_download_items || []))
const baseQueueItems = computed(() => dialogSource.value === 'annual' ? annualQueueItems.value : dialogSource.value === 'non_annual' ? nonAnnualQueueItems.value : (state.value.queue || []))
const pendingQueueItems = computed(() => baseQueueItems.value.filter(item => Number(item.resource_misses || 0) === 0))
const noResourceQueueItems = computed(() => baseQueueItems.value.filter(item => Number(item.resource_misses || 0) > 0))
const visibleQueueItems = computed(() => queueFilter.value === 'pending' ? pendingQueueItems.value : queueFilter.value === 'no_resource' ? noResourceQueueItems.value : baseQueueItems.value)
const isNewNoResource = item => Boolean(item?.is_new_movie) || (item?.age_days != null && Number(item.age_days) < 180)
const annualNoResourceItems = computed(() => (state.value.no_resource || []).filter(item => item.source === 'annual'))
const nonAnnualNoResourceItems = computed(() => (state.value.no_resource || []).filter(item => item.source !== 'annual'))
const nonAnnualNewNoResourceItems = computed(() => nonAnnualNoResourceItems.value.filter(isNewNoResource))
const nonAnnualOldNoResourceItems = computed(() => nonAnnualNoResourceItems.value.filter(item => !isNewNoResource(item)))
const baseNoResourceItems = computed(() => dialogSource.value === 'annual' ? annualNoResourceItems.value : dialogSource.value === 'non_annual' ? nonAnnualNoResourceItems.value : (state.value.no_resource || []))
const newNoResourceItems = computed(() => baseNoResourceItems.value.filter(isNewNoResource))
const oldNoResourceItems = computed(() => baseNoResourceItems.value.filter(item => !isNewNoResource(item)))
const ageFilteredNoResourceItems = computed(() => noResourceAgeTab.value === 'new' ? newNoResourceItems.value : noResourceAgeTab.value === 'old' ? oldNoResourceItems.value : baseNoResourceItems.value)
const subscribedNoResourceCount = computed(() => ageFilteredNoResourceItems.value.filter(item => Boolean(item.subscribed)).length)
const unsubscribedNoResourceCount = computed(() => ageFilteredNoResourceItems.value.filter(item => !item.subscribed).length)
const visibleNoResourceItems = computed(() => {
  if (noResourceSubFilter.value === 'subscribed') return ageFilteredNoResourceItems.value.filter(item => Boolean(item.subscribed))
  if (noResourceSubFilter.value === 'unsubscribed') return ageFilteredNoResourceItems.value.filter(item => !item.subscribed)
  return ageFilteredNoResourceItems.value
})
const diskGuard = computed(() => state.value.disk_guard || {})
const queueHeaders = [
  { title: '影片', key: 'title' },
  { title: '当前进度 / 状态', key: 'progress_status', sortable: false, width: 260 },
  { title: '加入时间', key: 'created_at', width: 165 },
  { title: '重试', key: 'attempts', width: 70 },
  { title: '操作', key: 'actions', sortable: false, width: 110 },
]
const noResourceHeaders = [
  { title: '影片', key: 'title' },
  { title: '上映时间', key: 'release_date', width: 112 },
  { title: '已上映', key: 'release_age_text', width: 108 },
  { title: 'MP订阅', key: 'subscribed', width: 96 },
  { title: '来源', key: 'source', width: 76 },
  { title: '最近检查', key: 'last_resource_check', width: 112 },
  { title: '操作', key: 'actions', sortable: false, width: 124 },
]
const historyHeaders = [
  { title: '影片', key: 'title' },
  { title: '提交时间', key: 'submitted_at', width: 190 },
  { title: '下载完成', key: 'download_completed_at', width: 190 },
  { title: '整理 / 入库', key: 'result', width: 190 },
]
const suppressedHeaders = [
  { title: '影片', key: 'title' },
  { title: '加入时间', key: 'added_at', width: 190 },
  { title: '操作', key: 'actions', sortable: false, width: 120 },
]
const diskHeaders = [
  { title: '种子', key: 'title' },
  { title: '分类', key: 'category', width: 130 },
  { title: '暂停时间', key: 'added_at', width: 190 },
]
const activeHeaders = [
  { title: '影片', key: 'title' },
  { title: '进度', key: 'progress', width: 240 },
  { title: '实时速度', key: 'speed', width: 150 },
  { title: '状态', key: 'state', width: 120 },
  { title: '剩余时间', key: 'eta', width: 120 },
]
const logHeaders = [
  { title: '时间', key: 'created_at', width: 170 },
  { title: '类型', key: 'category', width: 130 },
  { title: '内容', key: 'message' },
]

let refreshTimer
let monthlyRefreshTimer
let monthlyRefreshTick = 0
let messageTimer
let errorTimer
watch(message, value => {
  window.clearTimeout(messageTimer)
  if (value) messageTimer = window.setTimeout(() => { message.value = '' }, 3000)
})
watch(error, value => {
  window.clearTimeout(errorTimer)
  window.clearInterval(catalogSyncTimer)
  window.clearTimeout(catalogSearchTimer)
  if (value) errorTimer = window.setTimeout(() => { error.value = '' }, 3000)
})
function lockLocally() {
  window.localStorage.removeItem(accessTokenKey)
  window.clearInterval(refreshTimer)
  window.clearInterval(monthlyRefreshTimer)
  accessToken.value = ''
  accessReady.value = false
  dialog.value = ''
}

function startRefresh() {
  window.clearInterval(refreshTimer)
  refreshTimer = window.setInterval(() => loadStatus(true), 5000)
  window.clearInterval(monthlyRefreshTimer)
  monthlyRefreshTimer = window.setInterval(async () => {
    if (dialog.value !== 'monthly' || monthlyBusy.value) return
    monthlyRefreshTick += 1
    if (!monthlyView.value.batch_progress?.running && monthlyRefreshTick % 3 !== 0) return
    if (!monthlyArchiveYear.value && monthlyTaskId.value) {
      const task = (state.value.monthly_tasks || []).find(item => item.id === monthlyTaskId.value)
      if (task?.scan_state === 'complete') {
        monthlyArchiveYear.value = Number(task.year)
        monthlyArchiveMonth.value = Number(task.month)
      }
    }
    await loadMonthly()
  }, 3000)
}

async function checkAccess() {
  const token = window.localStorage.getItem(accessTokenKey) || ''
  if (!token) return
  loading.value = true
  try {
    const response = await props.api.post('plugin/SmartMoviePush/auth_check', { access_token: token })
    const body = envelope(response)
    if (!body?.success || !body?.unlocked) {
      lockLocally()
      return
    }
    accessToken.value = token
    accessReady.value = true
    await loadStatus()
    startRefresh()
  } catch (err) {
    error.value = err?.message || '验证插件访问权限失败'
  } finally {
    loading.value = false
  }
}

async function unlockAccess() {
  if (!accessPassword.value) {
    error.value = '请输入插件访问密码'
    return
  }
  loading.value = true
  error.value = ''
  try {
    const response = await props.api.post('plugin/SmartMoviePush/auth_unlock', { password: accessPassword.value })
    const body = envelope(response)
    if (!body?.success || !body?.access_token) {
      error.value = body?.message || '密码错误'
      return
    }
    accessToken.value = body.access_token
    window.localStorage.setItem(accessTokenKey, body.access_token)
    accessPassword.value = ''
    accessReady.value = true
    message.value = '插件已解锁'
    await loadStatus()
    startRefresh()
  } catch (err) {
    error.value = err?.message || '解锁失败'
  } finally {
    loading.value = false
  }
}

onMounted(async () => {
  await checkAccess()
})
onUnmounted(() => {
  window.clearInterval(refreshTimer)
  window.clearInterval(monthlyRefreshTimer)
  window.clearTimeout(historySearchTimer)
  window.clearTimeout(monthlySearchTimer)
  window.clearTimeout(messageTimer)
  window.clearTimeout(errorTimer)
})
</script>

<template>
  <VContainer ref="pageRoot" fluid class="pa-2">
    <VAlert v-if="error" type="error" variant="tonal" class="mb-3" closable>{{ error }}</VAlert>
    <VAlert v-if="message" type="success" variant="tonal" class="mb-3" closable>{{ message }}</VAlert>

    <VCard v-if="!accessReady" variant="tonal" color="primary" class="access-lock-card pa-6 mx-auto mt-8">
      <div class="d-flex align-center ga-3 mb-4">
        <VAvatar color="primary" variant="tonal"><VIcon icon="mdi-lock" /></VAvatar>
        <div>
          <div class="text-h6 font-weight-bold">智能下载电影资源_惹咪之北</div>
          <div class="text-body-2 text-medium-emphasis">私人插件，首次使用请联系 @SDFSDFSF12321 获取密码。验证成功后当前浏览器会记住。</div>
        </div>
      </div>
      <VTextField v-model="accessPassword" label="插件访问密码" type="password" autocomplete="current-password" prepend-inner-icon="mdi-key" autofocus :disabled="loading" @keyup.enter="unlockAccess" />
      <VBtn color="primary" block size="large" :loading="loading" @click="unlockAccess">解锁插件</VBtn>
    </VCard>

    <template v-else>
    <div class="page-switcher mb-4">
      <div class="page-switcher-tabs" role="tablist" aria-label="插件页面">
        <VBtn :variant="activePage === 'random' ? 'flat' : 'text'" :color="activePage === 'random' ? 'primary' : undefined" role="tab" :aria-selected="activePage === 'random'" @click="switchPage('random')">随机下载</VBtn>
        <VBtn :variant="activePage === 'catalog' ? 'flat' : 'text'" :color="activePage === 'catalog' ? 'primary' : undefined" role="tab" :aria-selected="activePage === 'catalog'" @click="switchPage('catalog')">电影片库</VBtn>
        <VBtn :variant="activePage === 'charts' ? 'flat' : 'text'" :color="activePage === 'charts' ? 'primary' : undefined" role="tab" :aria-selected="activePage === 'charts'" @click="switchPage('charts'); if (!annualChartYears.length) loadAnnualCharts()">年度榜单</VBtn>
        <VBtn :variant="activePage === 'telegram' ? 'flat' : 'text'" :color="activePage === 'telegram' ? 'primary' : undefined" role="tab" :aria-selected="activePage === 'telegram'" @click="switchPage('telegram')">Telegram 设置</VBtn>
      </div>
      <VChip size="small" variant="tonal" color="primary" class="page-version page-version-clickable" title="点击检查并升级到 GitHub 最新版" @click="openUpgradeDialog">v{{ summary.plugin_version || '1.0.12' }}</VChip>
    </div>
    <div v-if="activePage === 'random'" class="page-panel" role="tabpanel">
    <div class="status-grid mb-3">
      <div class="status-item">
        <VCard variant="tonal" :color="controlForm.enabled ? 'success' : 'secondary'" class="pa-4 h-100 status-card">
          <div class="d-flex align-center justify-space-between ga-3">
            <div><div class="text-caption">插件状态</div><div class="text-h6 font-weight-bold">{{ controlForm.enabled ? '已启用' : '已关闭' }}</div></div>
            <VSwitch v-model="controlForm.enabled" color="success" hide-details :loading="loading" @update:model-value="value => saveControlSettings({ enabled: value })" />
          </div>
        </VCard>
      </div>
      <div class="status-item">
        <VCard variant="tonal" color="primary" class="pa-4 h-100 status-card">
          <div class="d-flex align-center justify-space-between mb-2"><div><div class="text-caption">定时推送</div><div class="text-h6 font-weight-bold">{{ diskGuard.active ? '硬盘保护暂停' : (controlForm.auto_push ? '已开启' : '已暂停') }}</div></div><VSwitch v-model="controlForm.auto_push" color="primary" hide-details :disabled="!controlForm.enabled" @update:model-value="value => saveControlSettings({ auto_push: value })" /></div>
          <VSelect v-model="controlForm.push_interval_minutes" :items="intervalItems" density="compact" label="推送间隔" hide-details :disabled="!controlForm.enabled" @update:model-value="value => saveControlSettings({ push_interval_minutes: value })" />
        </VCard>
      </div>
      <div class="status-item">
        <VCard variant="tonal" color="info" class="pa-4 h-100 list-card status-card" @click="openActive('non_annual')">
          <div class="d-flex align-center justify-space-between"><div><div class="text-caption">随机/其他正在下载</div><div class="text-h6 font-weight-bold">{{ summary.non_annual_active_downloads || 0 }}</div><div class="text-caption mt-1">随机/其他占用 {{ summary.non_annual_occupied_download_slots || 0 }}/{{ summary.max_active_downloads || 20 }}</div></div><VIcon icon="mdi-chevron-right" /></div>
        </VCard>
      </div>
      <div class="status-item">
        <VCard variant="tonal" color="secondary" class="pa-4 h-100 list-card status-card" @click="openQueue('non_annual')">
          <div class="d-flex align-center justify-space-between"><div><div class="text-caption">随机/其他等候下载</div><div class="text-h6 font-weight-bold">{{ nonAnnualQueueItems.length }}</div><div class="text-caption mt-1">搜索、取消任务或批量清空</div></div><VIcon icon="mdi-chevron-right" /></div>
        </VCard>
      </div>
      <div class="status-item">
        <VCard variant="tonal" color="info" class="pa-4 h-100 list-card status-card" @click="openNoResource('non_annual', 'new')">
          <div class="d-flex align-center justify-space-between"><div><div class="text-caption">新电影无资源</div><div class="text-h6 font-weight-bold">{{ nonAnnualNewNoResourceItems.length }}</div><div class="text-caption mt-1">6个月内上映 · 手动重查/发送下载</div></div><VIcon icon="mdi-chevron-right" /></div>
        </VCard>
      </div>
      <div class="status-item">
        <VCard variant="tonal" color="warning" class="pa-4 h-100 list-card status-card" @click="openNoResource('non_annual', 'old')">
          <div class="d-flex align-center justify-space-between"><div><div class="text-caption">随机无资源</div><div class="text-h6 font-weight-bold">{{ nonAnnualOldNoResourceItems.length }}</div><div class="text-caption mt-1">6个月前老片 · 首次无资源永久过滤</div></div><VIcon icon="mdi-chevron-right" /></div>
        </VCard>
      </div>
      <div class="status-item">
        <VCard variant="tonal" color="primary" class="pa-4 h-100 list-card status-card" @click="openHistory('non_annual')">
          <div class="d-flex align-center justify-space-between"><div><div class="text-caption">随机/其他下载记录</div><div class="text-h6 font-weight-bold">{{ summary.non_annual_history_count || 0 }}</div><div class="text-caption mt-1">按时间段筛选</div></div><VIcon icon="mdi-chevron-right" /></div>
        </VCard>
      </div>
      <div class="status-item">
        <VCard variant="tonal" color="error" class="pa-4 h-100 list-card status-card" @click="dialog = 'suppressed'">
          <div class="d-flex align-center justify-space-between"><div><div class="text-caption">不再推送列表</div><div class="text-h6 font-weight-bold">{{ state.suppressed.length }}</div><div class="text-caption mt-1">搜索、取消排除或批量清空</div></div><VIcon icon="mdi-chevron-right" /></div>
        </VCard>
      </div>
      <div class="status-item">
        <VCard variant="tonal" color="info" class="pa-4 h-100 list-card status-card" @click="openBucketRulesDialog">
          <div class="d-flex align-center justify-space-between"><div><div class="text-caption">选片分组与排序（豆瓣）</div><div class="text-subtitle-1 font-weight-bold mt-1">{{ activeBucketSummary }}</div><div class="text-caption mt-1">拖动调整顺序 · 独立设评分/人数</div></div><VIcon icon="mdi-tune-variant" /></div>
        </VCard>
      </div>
      <div class="status-item">
        <VCard variant="tonal" color="success" class="pa-4 h-100 list-card status-card" @click="openYiyiLibrary">
          <div class="d-flex align-center justify-space-between">
            <div>
              <div class="text-caption">YiYi 媒体库</div>
              <div class="text-h6 font-weight-bold">{{ summary.yiyi_library?.total || 0 }}</div>
              <div class="text-caption mt-1">电影 {{ summary.yiyi_library?.movie_count || 0 }} · 动漫电影 {{ summary.yiyi_library?.anime_movie_count || 0 }}</div>
            </div>
            <VIcon icon="mdi-chevron-right" />
          </div>
        </VCard>
      </div>
      <div class="status-item disk-guard-item">
      <VCard variant="tonal" :color="diskGuard.active ? 'error' : 'success'" class="pa-3 h-100 disk-guard-card">
        <div class="d-flex align-center justify-space-between ga-2 mb-2">
          <div class="min-w-0">
            <div class="text-subtitle-1 font-weight-bold">硬盘空间保护</div>
          <div class="text-caption text-truncate">{{ diskGuard.active ? '保护中：定时推送与新下载暂停，旧下载继续' : '正常：允许推送与新增下载' }}</div>
          </div>
          <div class="text-right text-no-wrap">
            <div class="text-h6 font-weight-bold">剩余 {{ diskGuard.free_gb ?? 0 }}G</div>
            <div class="text-caption">暂停 {{ diskGuard.waiting_count || 0 }} 个</div>
          </div>
        </div>
        <div class="disk-controls-grid">
          <VSwitch v-model="diskForm.disk_guard_enabled" label="启用保护" color="success" density="compact" hide-details />
          <VTextField v-model="diskForm.disk_guard_path" label="检测路径" density="compact" hide-details />
          <VTextField v-model.number="diskForm.disk_guard_threshold_gb" label="停止新增（G）" type="number" density="compact" hide-details />
          <VTextField v-model.number="diskForm.disk_guard_recover_gb" label="允许恢复（G）" type="number" density="compact" hide-details />
        </div>
        <div class="mt-2 d-flex align-center flex-wrap ga-2">
          <VBtn size="small" color="primary" variant="tonal" :loading="loading" @click="saveDiskGuard">保存</VBtn>
          <VBtn size="small" variant="tonal" :loading="loading" @click="runAction('disk_guard_check')">立即检查</VBtn>
          <VBtn v-if="diskGuard.active && !diskGuard.acked" size="small" color="warning" variant="tonal" :loading="loading" @click="runAction('disk_guard_ack', { incident_id: diskGuard.incident_id })">收到，停止提醒</VBtn>
          <VBtn v-if="diskGuard.active" size="small" color="success" variant="tonal" :loading="loading" @click="runAction('disk_guard_resume')">清理后恢复</VBtn>
          <VBtn v-if="diskGuard.waiting_count" size="small" variant="text" @click="dialog = 'disk'">查看暂停种子</VBtn>
          <span class="text-caption disk-rule-text">{{ diskGuard.active && diskGuard.recovered ? `已达到 ${diskGuard.recover_gb}G 恢复线，请手动恢复。` : `低于 ${diskGuard.threshold_gb}G 停止新增，清理到 ${diskGuard.recover_gb}G 后恢复。` }}</span>
        </div>
        <VAlert v-if="diskGuard.last_error" type="warning" variant="tonal" density="compact" class="mt-2">{{ diskGuard.last_error }}</VAlert>
      </VCard>
      </div>
    </div>

    <VCard variant="outlined" class="pa-4 mb-0">
      <div class="text-h6 mb-1">推送与下载数量</div>
      <div class="text-caption text-medium-emphasis mb-3">顶部「定时推送」开关联动“每轮搜索/推送”：按顶部所选间隔执行，搜到即推下载，超出同时下载上限自动进等候候选；24h 搜索达上限会自动关闭「定时推送」保护站点额度。「立即运行」不受定时开关影响。</div>
      <VRow dense class="settings-row push-settings-row">
        <VCol cols="6" md="3"><VTextField v-model.number="pushForm.max_searches" label="每轮搜索/推送（部，默认 25）" type="number" :min="1" :max="200" density="compact" hint="搜索即推送：命中立刻下，满下载上限进等候候选" persistent-hint /></VCol>
        <VCol cols="6" md="3"><VTextField v-model.number="pushForm.test_limit" label="立即运行数量（部）" type="number" :min="1" :max="50" density="compact" /></VCol>
        <VCol cols="6" md="3"><VTextField v-model.number="pushForm.max_active_downloads" label="随机/其他同时下载上限（部）" type="number" :min="1" :max="100" density="compact" /></VCol>
        <VCol cols="6" md="3"><VTextField v-model.number="pushForm.pt_daily_limit" label="24h 站点搜索上限（默认 750）" type="number" :min="0" :max="5000" density="compact" :hint="summary.pt_recover_at ? `24h 已用 ${summary.pt_used_24h || 0} / ${summary.pt_daily_limit ?? 750} 次（已达上限，预计 ${summary.pt_recover_at} 恢复，恢复后自动测通、重开定时推送并推 TG）` : `24h 已用 ${summary.pt_used_24h || 0} / ${summary.pt_daily_limit ?? 750} 次；达上限自动关定时推送（0 不限）`" persistent-hint /></VCol>
        <VCol cols="6" md="3"><VTextField v-model.number="pushForm.min_seeders" label="最低做种人数（默认 10）" type="number" :min="0" :max="10000" density="compact" hint="先匹配 MoviePilot 规则，再筛选做种人数；0 为关闭。" persistent-hint /></VCol>
        <VCol cols="6" md="3"><VTextField v-model.number="pushForm.min_score" label="全局兜底豆瓣分" type="number" :min="0" :max="10" :step="0.1" density="compact" hint="默认 6 分；提高后候选更少但平均质量更高" persistent-hint /></VCol>
        <VCol cols="6" md="3"><VTextField v-model.number="pushForm.min_votes" label="全局兜底评价人数" type="number" :min="0" :max="100000" density="compact" hint="0 为不限制；应用于随机下载全部分组" persistent-hint /></VCol>
        <VCol cols="12" md="3"><VSelect v-model="pushForm.site_ids" :items="summary.site_options || []" item-title="title" item-value="value" label="资源搜索站点（可多选）" multiple chips closable-chips density="compact" hint="读取 MoviePilot 已配置站点" persistent-hint /></VCol>
        <VCol cols="12" md="6"><VCombobox v-model="pushForm.excluded_countries" :items="summary.country_options || []" label="排除国家/地区（可多选或手输，自动选片跳过）" multiple chips closable-chips density="compact" hint="随机自动下载与年度榜单默认跳过所选国家电影（默认排除印度）；海报墙手动发送不受限" persistent-hint /></VCol>
        <VCol cols="6" md="3"><VTextField v-model.number="pushForm.queue_pause_threshold" label="等候队列保护上限（部，默认 100）" type="number" :min="0" :max="5000" density="compact" hint="等候队列 ≥ 此值时跳过整点随机推送（不关开关），降至以下自动恢复；0 不限" persistent-hint /></VCol>
      </VRow>
      <div class="d-flex flex-wrap ga-2">
        <VBtn color="primary" variant="tonal" :loading="loading" @click="savePushSettings">保存推送与下载设置</VBtn>
        <VBtn color="success" variant="tonal" :loading="loading" :disabled="!controlForm.enabled" @click="runAction('run_once')">立即运行</VBtn>
        <VBtn color="error" variant="tonal" :loading="loading" @click="runAction('clear_cache')">清空扫描缓存</VBtn>
        <VBtn color="info" variant="tonal" @click="openLogs('random')">查看随机日志</VBtn>
        <VBtn variant="text" icon="mdi-refresh" :loading="loading" @click="loadStatus()" />
      </div>
      <VAlert v-if="latestRandomLog" class="mt-3" :type="latestRandomLog.level === 'error' ? 'error' : latestRandomLog.level === 'warning' ? 'warning' : 'info'" variant="tonal" density="compact">
        {{ latestRandomLog.category }}：{{ logPreview(latestRandomLog.message) }} · {{ formatLogTime(latestRandomLog.created_at) }}
      </VAlert>
    </VCard>
    </div>

    <div v-else-if="activePage === 'catalog'" class="page-panel" role="tabpanel">
    <VCard variant="outlined" class="pa-4 mb-0">
      <div class="d-flex flex-wrap align-center justify-space-between ga-2 mb-1">
        <div class="text-h6">本地豆瓣电影片库（免登录 · 全分类）</div>
        <div class="d-flex flex-wrap ga-2">
          <VBtn color="primary" variant="flat" prepend-icon="mdi-view-grid" @click="openCatalogWall">打开豆瓣片库海报墙</VBtn>
          <VBtn variant="tonal" color="success" :loading="catalogBusyAction === 'sync_emby'" @click="syncCatalogEmby">{{ catalogBusyAction === 'sync_emby' ? '核对中…' : '立即核对媒体库' }}</VBtn>
          <VBtn variant="tonal" color="info" :loading="catalogBusyAction === 'backup'" @click="backupCatalogDb">{{ catalogBusyAction === 'backup' ? '备份中…' : '备份数据库' }}</VBtn>
        </div>
      </div>
      <div class="text-caption text-medium-emphasis mb-3">数据持久化在 /config/smartmoviepush_douban.db（升级不丢失，仅存元数据、海报走 CDN 懒加载）；已兼容 Emby 与 YiYi Media，每 10 分钟自动核对新增与删除并在海报右上角打圆圈标。</div>
      <div class="d-flex flex-wrap align-center ga-2 mb-3">
        <VChip size="small" variant="tonal" color="primary">总收录 {{ catalogStats.total || 0 }} 部</VChip>
        <VChip size="small" variant="tonal" color="success">已入库 {{ catalogStats.in_emby || 0 }} 部</VChip>
        <VChip size="small" variant="tonal" color="warning">未入库 {{ catalogStats.not_in_emby || 0 }} 部</VChip>
        <VChip size="small" variant="tonal" color="secondary">数据库 {{ catalogStats.db_size_mb || 0 }} MB</VChip>
        <VChip v-if="catalogStats.last_emby_sync_at" size="small" variant="tonal">最近核对 {{ catalogStats.last_emby_sync_at }}</VChip>
      </div>
      <div class="monthly-task-row pa-3 mb-3">
        <div class="text-subtitle-2 font-weight-bold mb-2">快速同步豆瓣榜单（正在热映 + 豆瓣热门 + Top250 + 最新热度；每日 04:10 自动增量更新）</div>
        <div class="d-flex flex-wrap align-center ga-2">
          <VBtn color="success" variant="tonal" :loading="isQuickSyncRunning" :disabled="isYearsSyncRunning || catalogBusyAction === 'prune' || catalogBusyAction === 'clear'" @click="startCatalogRecentRefresh">{{ isQuickSyncRunning ? '快速同步中…' : '⚡ 一键快速同步豆瓣榜单（约 20 秒）' }}</VBtn>
          <VBtn v-if="isQuickSyncRunning && catalogSync.running" color="error" variant="flat" size="small" :loading="catalogBusyAction === 'cancel'" @click="cancelCatalogSync">取消同步</VBtn>
        </div>
        <div v-if="(isQuickSyncRunning || (!catalogSync.running && catalogSync.params?.mode === 'quick' && catalogSync.message))" class="mt-3">
          <VProgressLinear v-if="isQuickSyncRunning" :model-value="catalogSync.percent || 0" color="success" height="6" rounded class="mb-1" />
          <div class="text-caption text-medium-emphasis">{{ catalogSync.phase ? `[${catalogSync.phase}] ` : '' }}{{ catalogSync.message || '正在同步豆瓣榜单…' }}</div>
        </div>
      </div>
      <div class="monthly-task-row pa-3 mb-3">
        <div class="text-subtitle-2 font-weight-bold mb-2">更新近 N 年片库与补漏（修正评分/评论人数并补全漏抓或新上映影片）</div>
        <div class="d-flex flex-wrap align-center ga-2 catalog-form-row">
          <VTextField v-model.number="catalogRefreshYears" label="更新近几年（如 1、2、3、5）" type="number" :min="1" :max="80" density="compact" hide-details class="catalog-field" :disabled="catalogSync.running" />
          <VBtn color="info" variant="tonal" :loading="isRecentSyncRunning" :disabled="isQuickSyncRunning || isYearsSyncRunning || catalogBusyAction === 'prune' || catalogBusyAction === 'clear'" @click="startCatalogRecentYears">{{ isRecentSyncRunning ? `近 ${catalogRefreshYears || 2} 年更新中…` : `更新近 ${catalogRefreshYears || 2} 年并补漏` }}</VBtn>
          <VBtn v-if="isRecentSyncRunning && catalogSync.running" color="error" variant="flat" size="small" :loading="catalogBusyAction === 'cancel'" @click="cancelCatalogSync">取消更新</VBtn>
        </div>
        <div v-if="(isRecentSyncRunning || (!catalogSync.running && catalogSync.params?.mode === 'recent' && catalogSync.message))" class="mt-3">
          <VProgressLinear v-if="isRecentSyncRunning" :model-value="catalogSync.percent || 0" color="info" height="6" rounded class="mb-1" />
          <div class="text-caption text-medium-emphasis">{{ catalogSync.phase ? `[${catalogSync.phase}] ` : '' }}{{ catalogSync.message || '正在更新近几年豆瓣片库…' }}</div>
        </div>
      </div>
      <div class="monthly-task-row pa-3">
        <div class="text-subtitle-2 font-weight-bold mb-2">按年份全量拉取豆瓣片库（支持 1950~今年，每年最多拉取 500 部豆瓣热门，支持最低评分与评价人数过滤，随时可取消）</div>
        <div class="d-flex flex-wrap align-center ga-2 catalog-form-row">
          <VTextField v-model="catalogSyncForm.min_score" label="拉取最低豆瓣分(留空不限)" type="number" step="0.1" density="compact" hide-details class="catalog-field" :disabled="catalogSync.running" />
          <VTextField v-model="catalogSyncForm.min_votes" label="最低评价人数(留空不限)" type="number" density="compact" hide-details class="catalog-field" :disabled="catalogSync.running" />
          <VTextField v-model="catalogSyncForm.start_year" label="起始年份(默认1950)" type="number" density="compact" hide-details class="catalog-field-sm" :disabled="catalogSync.running" />
          <VTextField v-model="catalogSyncForm.end_year" label="结束年份(默认今年)" type="number" density="compact" hide-details class="catalog-field-sm" :disabled="catalogSync.running" />
          <VBtn color="primary" variant="tonal" :loading="isYearsSyncRunning" :disabled="isQuickSyncRunning || catalogBusyAction === 'prune' || catalogBusyAction === 'clear'" @click="startCatalogSync">{{ isYearsSyncRunning ? '全量拉取中…' : '开始按年份拉取入库' }}</VBtn>
          <VBtn v-if="isYearsSyncRunning && catalogSync.running" color="error" variant="flat" size="small" :loading="catalogBusyAction === 'cancel'" @click="cancelCatalogSync">取消拉取</VBtn>
        </div>
        <div v-if="(isYearsSyncRunning || (!catalogSync.running && catalogSync.params?.mode === 'years' && catalogSync.message))" class="mt-3">
          <VProgressLinear v-if="isYearsSyncRunning" :model-value="catalogSync.percent || 0" color="primary" height="6" rounded class="mb-1" />
          <div class="text-caption text-medium-emphasis">{{ catalogSync.phase ? `[${catalogSync.phase}] ` : '' }}{{ catalogSync.message || '正在按年份拉取豆瓣片库…' }}</div>
        </div>
      </div>
      <div class="monthly-task-row pa-3 mt-3">
        <div class="text-subtitle-2 font-weight-bold mb-2">清理与重置片库（调试门槛专用；只清理本地豆瓣片库记录，不会删除 Emby 电影）</div>
        <div class="d-flex flex-wrap align-center ga-2 catalog-form-row">
          <VTextField v-model="catalogPruneForm.min_score" label="删除低于豆瓣分(留空不限)" type="number" step="0.1" density="compact" hide-details class="catalog-field" :disabled="catalogSync.running || catalogBusyAction === 'prune' || catalogBusyAction === 'clear'" />
          <VTextField v-model="catalogPruneForm.min_votes" label="删除低于评价人数(留空不限)" type="number" density="compact" hide-details class="catalog-field" :disabled="catalogSync.running || catalogBusyAction === 'prune' || catalogBusyAction === 'clear'" />
          <VSwitch v-model="catalogPruneForm.keep_in_emby" label="保留已入库" color="success" density="compact" hide-details :disabled="catalogSync.running" />
          <VBtn color="warning" variant="tonal" :loading="catalogBusyAction === 'prune'" :disabled="catalogSync.running || catalogBusyAction === 'clear'" @click="pruneCatalogMovies">{{ catalogBusyAction === 'prune' ? '清理中…' : '按条件清理' }}</VBtn>
          <VBtn color="error" variant="tonal" :loading="catalogBusyAction === 'clear'" :disabled="catalogSync.running || catalogBusyAction === 'prune'" @click="clearCatalogAll">{{ catalogBusyAction === 'clear' ? '清空中…' : '清空整个片库' }}</VBtn>
        </div>
      </div>
    </VCard>
    </div>

    <div v-else-if="activePage === 'charts'" class="page-panel" role="tabpanel">
    <VCard variant="outlined" class="pa-4 mb-0">
      <div class="d-flex flex-wrap align-center justify-space-between ga-2 mb-2">
        <div class="text-h6 font-weight-bold">豆瓣年度电影榜单</div>
        <div class="text-caption text-medium-emphasis">填相同年份查单年榜单，填起止年份查多年区间榜单；支持全选后一键推送下载</div>
      </div>
      <div class="d-flex flex-wrap align-center ga-2 mb-3 catalog-form-row">
        <VTextField v-model.number="annualChartForm.year_from" label="起始年份" type="number" :min="1950" :max="2030" density="compact" hide-details class="catalog-field-sm" />
        <VTextField v-model.number="annualChartForm.year_to" label="结束年份" type="number" :min="1950" :max="2030" density="compact" hide-details class="catalog-field-sm" />
        <VSelect v-model="annualChartForm.top_n" :items="[50, 100, 200, 300, 400, 500, 1000]" label="每年 Top 数量" density="compact" hide-details class="catalog-field-sm" @update:model-value="loadAnnualCharts" />
        <VSelect v-model="annualChartForm.sort" :items="[{ title: '豆瓣高分榜', value: 'score_desc' }, { title: '豆瓣热门榜', value: 'votes_desc' }]" item-title="title" item-value="value" label="榜单类型" density="compact" hide-details class="catalog-field-sm" @update:model-value="loadAnnualCharts" />
        <VSelect v-model="annualChartForm.country" :items="catalogCountries" item-title="title" item-value="value" label="地区" density="compact" hide-details class="catalog-field-sm" @update:model-value="loadAnnualCharts" />
        <VSelect v-model="annualChartForm.genre" :items="catalogGenres" item-title="title" item-value="value" label="类型" density="compact" hide-details class="catalog-field-sm" @update:model-value="loadAnnualCharts" />
        <VTextField v-model.number="annualChartForm.min_votes" label="最低评价人数" type="number" :min="0" :step="1000" density="compact" hide-details class="catalog-field-sm" />
        <VSwitch v-model="annualChartForm.unowned_only" label="仅看未入库" color="success" density="compact" hide-details @update:model-value="loadAnnualCharts" />
        <VSwitch v-model="annualChartForm.apply_excluded_countries" label="过滤排除地区" color="warning" density="compact" hide-details @update:model-value="loadAnnualCharts" />
        <VBtn color="primary" variant="flat" :loading="annualChartBusy" @click="loadAnnualCharts">{{ annualChartBusy ? '加载中…' : '查询榜单' }}</VBtn>
      </div>
      <div class="d-flex flex-wrap align-center justify-space-between ga-2 mb-4">
        <div class="d-flex flex-wrap align-center ga-2">
          <VBtn size="small" variant="tonal" :disabled="!annualChartTotal" @click="selectAllAnnualChartUnowned">全选当前未入库</VBtn>
          <VBtn size="small" variant="text" :disabled="!annualChartSelected.length" @click="annualChartSelected = []">清空选择</VBtn>
          <VBtn size="small" color="success" variant="flat" :disabled="!annualChartSelected.length" :loading="loading" @click="queueAnnualChartMovies(false)">推送加入等候下载（{{ annualChartSelected.length }} 部）</VBtn>
          <VBtn size="small" color="warning" variant="flat" :disabled="!annualChartSelected.length" :loading="loading" @click="queueAnnualChartMovies(true)">⚡ 插队优先下载（{{ annualChartSelected.length }} 部）</VBtn>
        </div>
        <span class="text-caption text-medium-emphasis">共 {{ annualChartYears.length }} 个年份 · {{ annualChartTotal }} 部上榜影片</span>
      </div>
      <div v-if="annualChartBusy && !annualChartYears.length" class="text-center text-medium-emphasis pa-10">正在加载豆瓣年度榜单…</div>
      <div v-else-if="!annualChartYears.length" class="text-center text-medium-emphasis pa-10">当前年份区间暂无符合条件的榜单影片，可调低「最低评价人数」或扩大年份范围后重试。</div>
      <div v-else class="d-flex flex-column ga-5">
        <div v-for="grp in annualChartYears" :key="grp.year">
          <div class="d-flex align-center ga-2 mb-2">
            <VChip color="primary" variant="flat" size="small">{{ grp.year }} 年度电影榜单</VChip>
            <span class="text-caption text-medium-emphasis">{{ annualChartForm.unowned_only ? `未入库 ${grp.count} / Top ${grp.raw_top_count || grp.count}` : `Top ${grp.count}` }}</span>
          </div>
          <div class="mp-poster-grid">
            <div v-for="item in grp.items" :key="item.douban_id" class="mp-poster-card" :class="{ 'mp-poster-selected': annualChartSelected.includes(String(item.douban_id)) }" @click="openCatalogDetail(item)">
              <img v-if="item.poster_path" :src="catalogPosterUrl(item.poster_path)" referrerpolicy="no-referrer" :alt="item.title" loading="lazy" class="mp-poster-img" />
              <div v-else class="mp-poster-empty">
                <VIcon icon="mdi-movie-open" size="34" />
                <span class="text-caption mt-1 px-2 text-center">{{ item.title }}</span>
              </div>
              <span class="mp-badge-left">#{{ item.rank }}</span>
              <span class="mp-badge-score">{{ Number(item.vote_average || 0).toFixed(1) }}·{{ formatVotesShort(item.vote_count) }}</span>
              <span v-if="liveStatusLabel(item)" class="mp-status-pill" :class="`mp-status-${item.live_status}`">{{ liveStatusLabel(item) }}</span>
              <span v-if="item.in_emby" class="mp-emby-circle" title="已在媒体库入库">✓</span>
              <button v-else type="button" class="mp-select-circle" :class="{ active: annualChartSelected.includes(String(item.douban_id)) }" @click.stop="toggleAnnualChartSelect(item.douban_id)">
                <span v-if="annualChartSelected.includes(String(item.douban_id))">✓</span>
              </button>
              <div class="mp-poster-hover">
                <div class="mp-hover-year">{{ item.year }} · 豆瓣 {{ Number(item.vote_average || 0).toFixed(1) }}（{{ formatVotesShort(item.vote_count) }}）</div>
                <div class="mp-hover-title">{{ item.title }}</div>
                <div class="mp-hover-overview">{{ item.overview || '暂无简介' }}</div>
              </div>
            </div>
          </div>
        </div>
      </div>
    </VCard>
    </div>

    <div v-else class="page-panel" role="tabpanel">
    <VCard variant="outlined" class="pa-4 mb-0">
      <div class="d-flex align-center justify-space-between flex-wrap ga-2 mb-1">
        <div class="text-h6">Telegram 设置</div>
        <VSwitch v-model="telegramForm.telegram_enabled" label="启用 Telegram 通知与机器人" color="success" density="compact" hide-details :loading="loading" @update:model-value="saveTelegram" />
      </div>
      <div class="text-caption text-medium-emphasis mb-3">关闭开关将彻底停止本插件的 Telegram 推送与机器人轮询；开启后，三个输入框留空即跟随 MoviePilot 的 Telegram 通知设置，需要覆盖哪一项就直接输入哪一项。</div>
      <VRow dense class="settings-row telegram-settings-row">
        <VCol cols="12" md="4">
          <VTextField v-model="telegramForm.source" :disabled="!telegramForm.telegram_enabled" label="TG 机器人 Token 或 MP 实例名（可选）" type="password" autocomplete="off" density="compact" clearable :hint="telegramForm.source ? '' : '默认使用 MoviePilot TG 通知设置'" :persistent-hint="!telegramForm.source" />
        </VCol>
        <VCol cols="12" md="4">
          <VTextField v-model="telegramForm.admins_override" :disabled="!telegramForm.telegram_enabled" label="管理员 ID/用户名（可选）" density="compact" clearable placeholder="多个用逗号分隔" :hint="telegramForm.admins_override ? '' : '默认使用 MoviePilot TG 通知设置'" :persistent-hint="!telegramForm.admins_override" />
        </VCol>
        <VCol cols="12" md="4">
          <VTextField v-model="telegramForm.chat_id_override" :disabled="!telegramForm.telegram_enabled" label="通知群组/频道 Chat ID（可选）" density="compact" clearable :hint="telegramForm.chat_id_override ? '' : '默认使用 MoviePilot TG 通知设置'" :persistent-hint="!telegramForm.chat_id_override" />
        </VCol>
      </VRow>
      <VBtn color="primary" variant="tonal" :loading="loading" @click="saveTelegram">保存 Telegram 设置</VBtn>
      <VBtn color="info" variant="tonal" class="ml-2" :disabled="!telegramForm.telegram_enabled" :loading="loading" @click="runAction('telegram_test')">发送测试消息</VBtn>
    </VCard>
    </div>

    <VDialog v-model="dialogOpen" max-width="75rem" scrollable>
      <VCard v-if="dialog === 'active'" class="active-download-dialog" :title="dialogSource === 'annual' ? '年度正在下载 · 实时状态' : dialogSource === 'non_annual' ? '随机/其他正在下载 · 实时状态' : '全部正在下载 · 实时状态'">
        <VDialogCloseBtn @click="dialog = ''" />
        <VCardText>
          <VAlert v-if="!visibleActiveItems.length" type="info" variant="tonal" class="mb-3">当前没有此类正在下载的任务，或下载器暂未返回详情。</VAlert>
          <VDataTable v-else :headers="activeHeaders" :items="visibleActiveItems" v-model:items-per-page="tableItemsPerPage" :items-per-page-options="pageSizes" items-per-page-text="每页条数" density="compact" hover>
            <template #item.progress="{ item }"><div class="d-flex align-center ga-2"><VProgressLinear :model-value="item.progress" color="info" height="8" rounded /><span class="text-caption text-no-wrap">{{ item.progress }}%</span></div></template>
          </VDataTable>
          <div class="text-caption text-medium-emphasis mt-3">每 5 秒自动刷新。</div>
        </VCardText>
      </VCard>
      <VCard v-else-if="dialog === 'queue'">
        <VCardTitle class="d-flex flex-wrap align-center ga-3 pe-12 pt-4 pb-2">
          <span>{{ dialogSource === 'annual' ? '年度待下载候选' : dialogSource === 'non_annual' ? '随机/其他等候下载' : '全部等候下载' }}</span>
          <div class="d-flex align-center ga-1">
            <VBtn size="small" :variant="queueFilter === 'pending' ? 'flat' : 'tonal'" :color="queueFilter === 'pending' ? 'primary' : 'secondary'" @click="queueFilter = 'pending'">排队等候 ({{ pendingQueueItems.length }})</VBtn>
            <VBtn size="small" :variant="queueFilter === 'no_resource' ? 'flat' : 'tonal'" :color="queueFilter === 'no_resource' ? 'warning' : 'secondary'" @click="queueFilter = 'no_resource'">无资源 ({{ noResourceQueueItems.length }})</VBtn>
            <VBtn size="small" :variant="queueFilter === 'all' ? 'flat' : 'tonal'" :color="queueFilter === 'all' ? 'info' : 'secondary'" @click="queueFilter = 'all'">全部 ({{ baseQueueItems.length }})</VBtn>
          </div>
        </VCardTitle>
        <VDialogCloseBtn @click="dialog = ''" />
        <VCardText>
          <VAlert v-if="state.active_search" type="info" variant="tonal" density="compact" class="mb-3">
            🔍 当前正在站点 [{{ state.active_search.sites }}] 搜索 TMDB {{ state.active_search.tmdb_id }} 的可用资源…
          </VAlert>
          <div class="d-flex ga-2 mb-3"><VTextField v-model="queueSearch" label="搜索影片" prepend-inner-icon="mdi-magnify" clearable hide-details /><VBtn color="error" variant="tonal" @click="runAction('clear_queue', { source: dialogSource })">{{ dialogSource === 'annual' ? '清空年度候选' : dialogSource === 'non_annual' ? '清空随机/其他等候' : '批量清空' }}</VBtn></div>
          <VDataTable :headers="queueHeaders" :items="visibleQueueItems" :search="queueSearch" v-model:items-per-page="tableItemsPerPage" :items-per-page-options="pageSizes" item-value="key" density="compact" hover>
            <template #item.progress_status="{ item }">
              <VChip v-if="state.active_search && String(state.active_search.tmdb_id) === String(item.douban_id)" size="small" color="info" variant="flat">
                🔍 正在搜索 {{ state.active_search.sites }}…
              </VChip>
              <VChip v-else-if="Number(item.resource_misses || 0) > 0" size="small" color="warning" variant="tonal" :title="item.last_error || ''">
                无资源 ({{ item.resource_misses }}/2) · 冷却中
              </VChip>
              <VChip v-else-if="item.last_error" size="small" color="error" variant="tonal" :title="item.last_error">
                {{ String(item.last_error).slice(0, 18) }}
              </VChip>
              <VChip v-else size="small" color="secondary" variant="tonal">排队等候搜索</VChip>
              <div v-if="item.last_resource_check" class="text-caption text-medium-emphasis mt-1">上次查：{{ formatLogTime(item.last_resource_check) }}</div>
            </template>
            <template #item.created_at="{ item }">
              <div style="line-height: 1.25; white-space: nowrap;">
                <div>{{ formatShanghaiDateLines(item.created_at || item.added_at).date }}</div>
                <div class="text-caption text-medium-emphasis">{{ formatShanghaiDateLines(item.created_at || item.added_at).time }}</div>
              </div>
            </template>
            <template #item.actions="{ item }"><VBtn size="small" color="error" variant="tonal" @click="runAction('remove_queue', { key: item.key })">取消下载</VBtn></template>
          </VDataTable>
        </VCardText>
      </VCard>
      <VCard v-else-if="dialog === 'no_resource'">
        <VCardTitle class="d-flex flex-wrap align-center ga-3 pe-12 pt-4 pb-2">
          <span>{{ noResourceAgeTab === 'new' ? '新电影无资源（6个月内）' : noResourceAgeTab === 'old' ? '随机无资源（6个月前老片）' : (dialogSource === 'annual' ? '年度无资源' : '全部无资源电影') }}</span>
          <div class="d-flex align-center ga-1">
            <VBtn size="small" :variant="noResourceAgeTab === 'new' ? 'flat' : 'tonal'" :color="noResourceAgeTab === 'new' ? 'info' : 'secondary'" @click="noResourceAgeTab = 'new'">新电影无资源 ({{ newNoResourceItems.length }})</VBtn>
            <VBtn size="small" :variant="noResourceAgeTab === 'old' ? 'flat' : 'tonal'" :color="noResourceAgeTab === 'old' ? 'warning' : 'secondary'" @click="noResourceAgeTab = 'old'">老电影无资源 ({{ oldNoResourceItems.length }})</VBtn>
            <VBtn size="small" :variant="noResourceAgeTab === 'all' ? 'flat' : 'tonal'" :color="noResourceAgeTab === 'all' ? 'primary' : 'secondary'" @click="noResourceAgeTab = 'all'">全部 ({{ baseNoResourceItems.length }})</VBtn>
          </div>
          <div class="d-flex align-center ga-1 ms-2">
            <VBtn size="small" :variant="noResourceSubFilter === 'all' ? 'flat' : 'tonal'" :color="noResourceSubFilter === 'all' ? 'primary' : 'secondary'" @click="noResourceSubFilter = 'all'">显示全部 ({{ ageFilteredNoResourceItems.length }})</VBtn>
            <VBtn size="small" :variant="noResourceSubFilter === 'subscribed' ? 'flat' : 'tonal'" :color="noResourceSubFilter === 'subscribed' ? 'success' : 'secondary'" @click="noResourceSubFilter = 'subscribed'">已订阅 ({{ subscribedNoResourceCount }})</VBtn>
            <VBtn size="small" :variant="noResourceSubFilter === 'unsubscribed' ? 'flat' : 'tonal'" :color="noResourceSubFilter === 'unsubscribed' ? 'warning' : 'secondary'" @click="noResourceSubFilter = 'unsubscribed'">未订阅 ({{ unsubscribedNoResourceCount }})</VBtn>
          </div>
        </VCardTitle>
        <VDialogCloseBtn @click="dialog = ''" />
        <VCardText>
          <VAlert type="info" variant="tonal" density="compact" class="mb-3">首次未搜到符合规则的资源即自动移入此处并永久跳过，不再自动重搜浪费额度。6 个月内上映的归入「新电影无资源」，6 个月前的归入「老电影无资源」；点击右侧「发送下载」可立即重查并直接提交下载。</VAlert>
          <VAlert v-if="state.resource_recheck?.running || state.resource_recheck?.message" :type="state.resource_recheck?.running ? 'info' : 'success'" variant="tonal" density="compact" class="mb-3">{{ state.resource_recheck?.message }}（已查 {{ state.resource_recheck?.done || 0 }}/{{ state.resource_recheck?.total || 0 }}，找到 {{ state.resource_recheck?.found || 0 }}）</VAlert>
          <VAlert v-if="state.subscribe_job?.running || state.subscribe_job?.message" :type="state.subscribe_job?.running ? 'info' : (state.subscribe_job?.failed ? 'warning' : 'success')" variant="tonal" density="compact" class="mb-3">{{ state.subscribe_job?.message }}（进度 {{ state.subscribe_job?.done || 0 }}/{{ state.subscribe_job?.total || 0 }}，新增 {{ state.subscribe_job?.added || 0 }}，跳过 {{ state.subscribe_job?.existed || 0 }}，失败 {{ state.subscribe_job?.failed || 0 }}）</VAlert>
          <div class="d-flex flex-wrap ga-2 mb-3">
            <VTextField v-model="noResourceSearch" label="搜索影片" prepend-inner-icon="mdi-magnify" clearable hide-details style="min-width: 220px" />
            <VBtn color="primary" variant="tonal" :disabled="!noResourceSelected.length || state.resource_recheck?.running" @click="runAction('recheck_no_resource', { keys: noResourceSelected })">批量发送下载（{{ noResourceSelected.length }}）</VBtn>
            <VBtn color="success" variant="tonal" :loading="Boolean(state.subscribe_job?.running)" @click="runAction('subscribe_new_no_resource', { keys: noResourceSelected })">{{ state.subscribe_job?.running ? `后台转订阅中 (${state.subscribe_job?.done || 0}/${state.subscribe_job?.total || 0})` : (noResourceSelected.length ? `选中转 MP 订阅（${noResourceSelected.length}）` : '一键新片转 MP 订阅') }}</VBtn>
            <VBtn color="error" variant="tonal" :disabled="!noResourceSelected.length" @click="runAction('remove_no_resource', { keys: noResourceSelected })">移除选中</VBtn>
          </div>
          <VDataTable class="no-resource-table" v-model="noResourceSelected" show-select :headers="noResourceHeaders" :items="visibleNoResourceItems" :search="noResourceSearch" v-model:items-per-page="tableItemsPerPage" :items-per-page-options="pageSizes" item-value="key" density="compact" hover>
            <template #item.release_date="{ item }">{{ item.release_date && !String(item.release_date).endsWith('-01-01') ? item.release_date : '未知' }}</template>
            <template #item.release_age_text="{ item }">
              <VChip size="x-small" variant="tonal" :color="isNewNoResource(item) ? 'info' : 'secondary'">{{ item.release_age_text || '未知' }}</VChip>
            </template>
            <template #item.subscribed="{ item }">
              <VChip v-if="item.subscribed" size="x-small" variant="flat" color="success">已订阅</VChip>
              <VChip v-else-if="item.subscribe_error" size="x-small" variant="tonal" color="error" :title="item.subscribe_error">{{ item.subscribe_error.slice(0, 8) }}</VChip>
              <VChip v-else size="x-small" variant="tonal" color="secondary">未订阅</VChip>
            </template>
            <template #item.source="{ item }">{{ item.source === 'annual' ? '年度' : (isNewNoResource(item) ? '新片' : '老片') }}</template>
            <template #item.last_resource_check="{ item }">
              <div style="line-height: 1.25; white-space: nowrap;">
                <div>{{ formatShanghaiDateLines(item.last_resource_check).date }}</div>
                <div class="text-caption text-medium-emphasis">{{ formatShanghaiDateLines(item.last_resource_check).time }}</div>
              </div>
            </template>
            <template #item.actions="{ item }">
              <div class="d-flex ga-1">
                <VBtn size="small" color="success" variant="tonal" :disabled="state.resource_recheck?.running" @click="runAction('recheck_no_resource', { keys: [item.key] })">发送下载</VBtn>
                <VBtn size="small" color="error" variant="text" @click="runAction('remove_no_resource', { keys: [item.key] })">移除</VBtn>
              </div>
            </template>
          </VDataTable>
        </VCardText>
      </VCard>
      <VCard v-else-if="dialog === 'yiyi_library'" class="history-dialog" title="YiYiMedia 实时电影库">
        <VDialogCloseBtn @click="dialog = ''" />
        <VCardText>
          <VTabs v-model="yiyiLibCategory" show-arrows class="mb-3" @update:model-value="loadYiyiLibrary(true)">
            <VTab value="all">全部 {{ yiyiLibView.summary?.total ?? summary.yiyi_library?.total ?? 0 }}</VTab>
            <VTab v-for="cat in (yiyiLibView.summary?.categories || summary.yiyi_library?.categories || [])" :key="cat.name" :value="cat.name">
              {{ cat.name }} {{ cat.count }}
            </VTab>
          </VTabs>
          <div class="d-flex flex-wrap align-center ga-2 mb-3">
            <VTextField v-model="yiyiLibSearch" label="搜索电影名称 / 文件名 / TMDB ID" prepend-inner-icon="mdi-magnify" clearable density="compact" hide-details style="min-width: 240px; flex: 1;" @update:model-value="onYiyiSearchInput" />
            <VSelect v-model="yiyiLibSort" :items="[{ title: '上映日期（新→旧）', value: 'release_desc' }, { title: '上映日期（旧→新）', value: 'release_asc' }, { title: '文件大小（大→小）', value: 'size_desc' }]" item-title="title" item-value="value" label="排序" density="compact" hide-details style="max-width: 185px" @update:model-value="loadYiyiLibrary(true)" />
            <VBtn variant="tonal" :loading="yiyiLibBusy" @click="loadYiyiLibrary(false)">刷新</VBtn>
          </div>
          <div class="text-caption text-medium-emphasis mb-2">
            实时同步 YiYiMedia（每分钟自动更新）· 电影 {{ yiyiLibView.summary?.movie_count ?? summary.yiyi_library?.movie_count ?? 0 }} 部 · 动漫电影 {{ yiyiLibView.summary?.anime_movie_count ?? summary.yiyi_library?.anime_movie_count ?? 0 }} 部 · 当前匹配 {{ yiyiLibView.total || 0 }} 部（每页 100 部）
            <span v-if="yiyiLibView.summary?.updated_at"> · 同步于 {{ yiyiLibView.summary.updated_at }}</span>
          </div>
          <VDataTable :headers="yiyiLibHeaders" :items="yiyiLibView.items || []" :items-per-page="yiyiLibPageSize" hide-default-footer density="compact" hover>
            <template #item.title="{ item }">
              <div>
                <div class="font-weight-medium">{{ item.title }}</div>
                <div class="text-caption text-medium-emphasis text-truncate" style="max-width: 520px;" :title="item.file_name">{{ item.file_name }}</div>
              </div>
            </template>
            <template #item.category="{ item }">
              <VChip size="x-small" :color="item.group === '动漫电影' ? 'info' : 'primary'" variant="tonal">{{ item.category }}</VChip>
            </template>
            <template #item.release_date="{ item }">
              <span class="text-no-wrap">{{ item.release_date || (item.year ? String(item.year) : '-') }}</span>
            </template>
            <template #item.size_bytes="{ item }">
              <span class="text-no-wrap">{{ formatFileSizeBytes(item.size_bytes) }}</span>
            </template>
          </VDataTable>
          <div class="d-flex align-center justify-end ga-3 mt-3">
            <span class="text-caption">第 {{ yiyiLibView.page || 1 }} / {{ yiyiLibView.pages || 1 }} 页（共 {{ yiyiLibView.total || 0 }} 部）</span>
            <VBtn size="small" variant="tonal" :disabled="yiyiLibBusy || yiyiLibPage <= 1" @click="changeYiyiLibPage(-1)">上一页</VBtn>
            <VBtn size="small" variant="tonal" :disabled="yiyiLibBusy || yiyiLibPage >= (yiyiLibView.pages || 1)" @click="changeYiyiLibPage(1)">下一页</VBtn>
          </div>
        </VCardText>
      </VCard>
      <VCard v-else-if="dialog === 'history'" class="history-dialog" :title="historySource === 'annual' ? '年度下载记录' : historySource === 'non_annual' ? '随机/其他下载记录' : '全部下载记录'">
        <VDialogCloseBtn @click="dialog = ''" />
        <VCardText>
          <VTabs v-model="historyStatus" show-arrows class="mb-3">
            <VTab v-for="option in historyStatusOptions" :key="option.value" :value="option.value">
              {{ option.title }} {{ historyView.status_counts?.[option.value] ?? 0 }}
            </VTab>
          </VTabs>
          <div class="d-flex flex-wrap align-center ga-2 mb-3">
            <VSelect v-model="historyPeriod" :items="historyPeriodOptions" label="时间范围" density="compact" hide-details style="min-width: 170px; max-width: 200px" />
            <VSelect v-if="historyPeriod === 'date'" v-model="historyDate" :items="historyDateOptions.slice(1)" label="提交日期" density="compact" hide-details style="min-width: 180px; max-width: 220px" />
            <VTextField v-model="historySearch" label="搜索影片或 TMDB ID" prepend-inner-icon="mdi-magnify" clearable density="compact" hide-details style="min-width: 220px" />
            <VSelect v-model="historyPageSize" :items="pageSizes" label="每页条数" density="compact" hide-details style="max-width: 140px" />
            <VBtn variant="tonal" :loading="historyBusy" @click="loadHistory">刷新</VBtn>
            <VBtn v-if="historyStatus === 'unimported' && (historyView.total || 0) > 0" color="warning" variant="tonal" :loading="loading" @click="requeueUnimported()">一键核查并重下全部</VBtn>
          </div>
          <div class="text-caption text-medium-emphasis mb-2">当前列表 {{ historyView.total || 0 }} 条；{{ historySource === 'annual' ? '只显示明确标记为年度方式提交的任务；旧版未记录来源的任务不猜测归属。' : '仅统计本插件提交的任务，含历史归档。' }}默认每页 100 条。待入库＝下载完成、等待 MP 整理；已整理＝MP 已整理、等待上传及 Emby 扫描；已整理未入库＝整理超过 24 小时仍未在 Emby 找到，需排查上传、扫描或匹配情况。</div>
          <VDataTable :headers="historyHeaders" :items="historyView.items || []" :items-per-page="historyPageSize" hide-default-footer density="compact" hover>
            <template #item.submitted_at="{ item }">
              <div style="line-height: 1.25; white-space: nowrap;">
                <div>{{ formatShanghaiDateLines(item.submitted_at).date }}</div>
                <div class="text-caption text-medium-emphasis">{{ formatShanghaiDateLines(item.submitted_at).time }}</div>
              </div>
            </template>
            <template #item.download_completed_at="{ item }">
              <div style="line-height: 1.25; white-space: nowrap;">
                <div>{{ formatShanghaiDateLines(item.download_completed_at).date }}</div>
                <div class="text-caption text-medium-emphasis">{{ formatShanghaiDateLines(item.download_completed_at).time }}</div>
              </div>
            </template>
            <template #item.result="{ item }">
              <VChip size="small" :color="historyStatusMeta[item.view_status]?.color || 'secondary'" :title="item.organize_error || ''">{{ historyStatusMeta[item.view_status]?.title || '未知状态' }}</VChip>
              <VBtn v-if="item.view_status === 'unimported'" size="x-small" color="warning" variant="tonal" class="ml-2" :loading="loading" @click="requeueUnimported(item.record_uid)">核查重下</VBtn>
            </template>
          </VDataTable>
          <div class="d-flex align-center justify-end ga-3 mt-3">
            <span class="text-caption">第 {{ historyView.page || 1 }} / {{ Math.max(1, Math.ceil((historyView.total || 0) / historyPageSize)) }} 页</span>
            <VBtn size="small" variant="tonal" :disabled="historyBusy || historyPage <= 1" @click="changeHistoryPage(-1)">上一页</VBtn>
            <VBtn size="small" variant="tonal" :disabled="historyBusy || historyPage * historyPageSize >= (historyView.total || 0)" @click="changeHistoryPage(1)">下一页</VBtn>
          </div>
        </VCardText>
      </VCard>
      <VCard v-else-if="dialog === 'monthly'" :title="`${monthlyView.task?.year || monthlyForm.year} 年${Number(monthlyView.task?.month ?? monthlyForm.month) === 0 ? '全年' : `${monthlyView.task?.month ?? monthlyForm.month} 月`}电影名单`">
        <VDialogCloseBtn @click="dialog = ''" />
        <VCardText>
          <div v-if="monthlyEditMode" class="monthly-task-row pa-4 mb-3">
            <div class="text-subtitle-1 mb-3">{{ monthlyForm.task_id ? '修改任务并重扫' : '新建年度扫描' }}</div>
            <div class="d-flex flex-wrap align-center ga-3">
              <VTextField v-model.number="monthlyForm.min_score" label="全局兜底豆瓣分" type="number" min="0" max="10" step="0.1" density="comfortable" hide-details style="max-width: 190px" />
              <VTextField v-if="Number(monthlyForm.month) === 0" v-model.number="monthlyForm.min_votes" label="高口碑最低评价人数" type="number" min="0" max="10000" density="comfortable" hide-details style="max-width: 200px" />
              <VBtn color="primary" variant="tonal" size="default" :loading="loading" :disabled="!monthlyForm.task_id && (state.monthly_tasks || []).length >= 5" @click="saveMonthly">{{ monthlyForm.task_id ? '保存并重扫' : '创建并扫描（不下载）' }}</VBtn>
              <VBtn v-if="monthlyForm.task_id" variant="text" size="default" @click="monthlyEditMode = false">取消</VBtn>
            </div>
            <div v-if="!monthlyForm.task_id && (state.monthly_tasks || []).length >= 5" class="text-caption text-warning mt-2">已有 5 个任务，请先删除不需要的任务；已保存的月份名单不受删除影响。</div>
          </div>
          <div v-for="task in selectedMonthTasks" :key="task.id" class="monthly-task-row pa-3 mb-3">
            <div class="d-flex flex-wrap align-center justify-space-between ga-2">
              <div class="text-caption">扫描任务 ≥{{ task.min_score }} 分 · {{ task.scan_progress || '等待扫描' }}<span v-if="task.scan_error" class="text-error"> · {{ task.scan_error }}</span></div>
              <div class="d-flex flex-wrap ga-2">
                <VBtn size="default" variant="tonal" @click="editMonthly(task)">编辑任务</VBtn>
                <VBtn size="default" variant="tonal" :disabled="task.scan_state === 'running'" @click="runAction('monthly_rescan', { task_id: task.id })">重扫</VBtn>
                <VBtn size="default" color="error" variant="tonal" @click="runAction('monthly_delete', { task_id: task.id })">删除任务</VBtn>
              </div>
            </div>
            <div class="text-caption text-medium-emphasis mt-2">这里仅管理已保存的电影名单。勾选影片加入年度候选后，到首页控制推送。</div>
          </div>
          <VBtn v-if="monthlyArchiveYear && !selectedMonthTasks.length && !monthlyEditMode" size="default" variant="tonal" class="mb-3" @click="monthlyEditMode = true">创建年度扫描任务</VBtn>
          <VAlert v-if="!monthlyArchiveYear && !monthlyTaskId" type="info" variant="tonal" class="mb-3">此年度尚未扫描。设置最低评分和评价人数后点击“创建并扫描（不下载）”；完成后可勾选影片加入年度候选队列。</VAlert>
          <template v-if="monthlyArchiveYear || monthlyTaskId">
          <div class="d-flex flex-wrap align-center ga-2 mb-3">
            <VTextField v-model.number="monthlyMinScore" label="最低评分" type="number" min="0" max="10" step="0.1" density="compact" hide-details style="max-width: 125px" />
            <VSelect v-if="Number(monthlyArchiveMonth) === 0" v-model="annualCategory" :items="[{ title: '全部电影', value: 'all' }, { title: '主流电影', value: 'mainstream' }, { title: '高口碑电影', value: 'high_quality' }]" label="类型" density="compact" hide-details style="min-width: 155px; max-width: 180px" />
            <VSelect v-if="Number(monthlyArchiveMonth) === 0" v-model="annualReleaseMonth" :items="[{ title: '全年', value: 0 }, ...Array.from({ length: 12 }, (_, index) => ({ title: `${index + 1} 月`, value: index + 1 }))]" label="上映月份" density="compact" hide-details style="min-width: 135px; max-width: 155px" />
            <VSelect v-model="monthlyStatus" :items="monthlyStatusOptions.map(item => ({ title: `${item.title} ${monthlyView.counts?.[item.value] ?? (item.value === 'all' ? monthlyView.task?.candidate_count || 0 : 0)}`, value: item.value }))" label="状态" density="compact" hide-details style="min-width: 190px; max-width: 250px" />
            <VTextField v-model="monthlySearch" label="搜索电影或 TMDB ID" prepend-inner-icon="mdi-magnify" clearable density="compact" hide-details style="min-width: 220px" />
            <VSelect v-model="monthlyPageSize" :items="[{ title: '20', value: 20 }, { title: '50', value: 50 }, { title: '100', value: 100 }, { title: '1000（全部）', value: 1000 }]" label="每页条数" density="compact" hide-details style="max-width: 155px" @update:model-value="monthlyPage = 1; loadMonthly()" />
          </div>
          <div v-if="monthlyArchiveYear" class="d-flex flex-wrap align-center justify-start ga-2 mb-3">
            <VBtn variant="tonal" :loading="monthlyBusy" @click="loadMonthly(true)">立即核对 Emby</VBtn>
          </div>
          <div class="text-caption text-medium-emphasis mb-3">电影名单只读取 TMDB。勾选后先核对 Emby、MoviePilot 下载和随机等候队列；未重复的影片只进入年度候选。首页启动推送后才按年度独立空位逐部搜索 PT 并提交，不占随机下载名额。{{ monthlyView.emby_fresh ? '' : 'Emby 暂不可用，当前显示最近记录。' }}</div>
          <div v-if="monthlyView.batch_progress?.total" class="text-caption mb-3">批量下载：已处理 {{ monthlyView.batch_progress.done || 0 }}/{{ monthlyView.batch_progress.total }} · 已提交 {{ monthlyView.batch_progress.submitted || 0 }} · 等候 {{ monthlyView.batch_progress.queued || 0 }} · 跳过 {{ monthlyView.batch_progress.skipped || 0 }} · 失败 {{ monthlyView.batch_progress.errors || 0 }}<span v-if="monthlyView.batch_progress.message" class="text-error"> · {{ monthlyView.batch_progress.message }}</span></div>
          <div class="d-flex flex-wrap align-center ga-2 mb-3">
            <VBtn size="small" variant="tonal" :disabled="!(monthlyView.items || []).some(monthlyCanDownload)" @click="selectMonthlyPage">全选当前页</VBtn>
            <VBtn size="small" variant="text" :disabled="!monthlySelected.length" @click="monthlySelected = []">清空选择</VBtn>
            <VBtn size="small" color="success" :disabled="!monthlySelected.length || !monthlyArchiveYear || !controlForm.enabled" @click="downloadMonthlySelected">加入年度候选 {{ monthlySelected.length }} 部</VBtn>
          </div>
          <div v-if="!monthlyView.items?.length" class="text-center text-medium-emphasis pa-8">暂无符合当前筛选条件的电影</div>
          <div v-else class="monthly-movie-list">
            <div v-for="item in monthlyView.items" :key="item.douban_id" class="monthly-movie-row">
              <div class="monthly-row-check"><VCheckboxBtn :model-value="monthlySelected.includes(String(item.douban_id))" :disabled="!monthlyCanDownload(item)" density="compact" @update:model-value="toggleMonthlyMovie(item, $event)" /></div>
              <VImg v-if="posterUrl(item.poster_path)" :src="posterUrl(item.poster_path)" width="52" height="72" cover class="monthly-row-poster" />
              <div v-else class="monthly-row-poster monthly-row-poster-empty"><VIcon icon="mdi-movie-open" size="23" /></div>
              <div class="monthly-row-main">
                <a class="monthly-row-title" :href="`https://www.themoviedb.org/movie/${item.douban_id}?language=zh-CN`" target="_blank" rel="noopener noreferrer">{{ movieTitle(item) }} ({{ item.year }})</a>
                <div v-if="item.original_title && item.original_title !== movieTitle(item)" class="monthly-row-subtitle">{{ item.original_title }}</div>
                <div class="monthly-row-subtitle">{{ item.release_date || '日期未知' }}</div>
              </div>
              <div class="monthly-row-score">⭐ {{ Number(item.score || 0).toFixed(1) }}<span class="monthly-row-votes">{{ item.vote_count || 0 }} 人评价</span></div>
              <VChip size="small" :color="monthlyStatusColor(item)" class="monthly-row-status">{{ monthlyStatusLabel(item) }}</VChip>
            </div>
          </div>
          <div class="d-flex align-center justify-end ga-3 mt-3">
            <span class="text-caption">第 {{ monthlyView.page || 1 }} / {{ Math.max(1, Math.ceil((monthlyView.total || 0) / monthlyPageSize)) }} 页，共 {{ monthlyView.total || 0 }} 部</span>
            <VBtn size="small" variant="tonal" :disabled="monthlyBusy || monthlyPage <= 1" @click="monthlyPage--; loadMonthly()">上一页</VBtn>
            <VBtn size="small" variant="tonal" :disabled="monthlyBusy || monthlyPage * monthlyPageSize >= (monthlyView.total || 0)" @click="monthlyPage++; loadMonthly()">下一页</VBtn>
          </div>
          </template>
        </VCardText>
      </VCard>
      <VCard v-else-if="dialog === 'suppressed'" title="不再推送列表">
        <VDialogCloseBtn @click="dialog = ''" />
        <VCardText>
          <div class="d-flex ga-2 mb-3"><VTextField v-model="suppressedSearch" label="搜索影片" prepend-inner-icon="mdi-magnify" clearable hide-details /><VBtn color="error" variant="tonal" @click="runAction('clear_suppressed')">批量取消</VBtn></div>
          <VDataTable :headers="suppressedHeaders" :items="sortedSuppressed" :search="suppressedSearch" v-model:items-per-page="tableItemsPerPage" :items-per-page-options="pageSizes" item-value="tmdb_id" density="compact" hover>
            <template #item.actions="{ item }"><VBtn size="small" color="warning" variant="tonal" @click="runAction('remove_suppressed', { tmdb_id: item.tmdb_id || item.douban_id })">取消排除</VBtn></template>
          </VDataTable>
        </VCardText>
      </VCard>
      <VCard v-else-if="dialog === 'disk'" title="硬盘保护暂停的 qB 种子">
        <VDialogCloseBtn @click="dialog = ''" />
        <VCardText>
          <VAlert type="info" variant="tonal" class="mb-3">这里的种子没有删除；空间清理到恢复线后，在硬盘保护卡片点击“恢复添加/下载”。</VAlert>
          <VDataTable :headers="diskHeaders" :items="diskGuard.waiting || []" v-model:items-per-page="tableItemsPerPage" :items-per-page-options="pageSizes" density="compact" hover />
        </VCardText>
      </VCard>
      <VCard v-else-if="dialog === 'logs'" :title="logSource === 'annual' ? '年度下载日志' : '随机下载与插件日志'">
        <VDialogCloseBtn @click="dialog = ''" />
        <VCardText>
          <div class="d-flex ga-2 mb-3">
            <VTextField v-model="logSearch" label="搜索日志" prepend-inner-icon="mdi-magnify" clearable hide-details />
            <VBtn variant="tonal" class="flex-shrink-0" :loading="logsRefreshing" @click="refreshLogs">刷新</VBtn>
            <VBtn color="error" variant="tonal" @click="runAction('clear_logs', { source: logSource })">清空当前日志</VBtn>
          </div>
          <div class="text-caption text-medium-emphasis mb-2">共 {{ visibleLogs.length }} 条，包含定时任务及运行过程；每 5 秒自动刷新。{{ logsRefreshedAt ? `最近刷新：${logsRefreshedAt}。` : '' }}</div>
          <VDataTable :headers="logHeaders" :items="visibleLogs" :search="logSearch" v-model:items-per-page="tableItemsPerPage" :items-per-page-options="pageSizes" density="compact" hover>
            <template #item.created_at="{ item }"><span class="text-no-wrap">{{ formatLogTime(item.created_at) }}</span></template>
          </VDataTable>
        </VCardText>
      </VCard>
            <VCard v-else-if="dialog === 'upgrade'" title="检查更新 / 一键升级（GitHub）">
        <VDialogCloseBtn @click="dialog = ''" />
        <VCardText>
          <VAlert v-if="upgradeError" type="error" variant="tonal" density="compact" class="mb-3">{{ upgradeError }}</VAlert>
          <div v-if="upgradeBusy && !upgradeInfo" class="text-body-2 text-medium-emphasis py-4">正在从 GitHub 获取最新版本信息...</div>
          <template v-else-if="upgradeInfo">
            <div class="d-flex flex-wrap align-center ga-3 mb-3">
              <VChip size="small" variant="tonal" color="secondary">当前版本：v{{ upgradeInfo.current_version }}</VChip>
              <VChip size="small" variant="tonal" :color="upgradeInfo.has_update ? 'success' : 'primary'">GitHub 最新：v{{ upgradeInfo.latest_version }}</VChip>
              <VChip v-if="upgradeInfo.has_update" size="small" color="warning" variant="flat">发现新版本</VChip>
              <VChip v-else size="small" color="success" variant="tonal">已是最新版</VChip>
            </div>
            <div v-if="upgradeInfo.history?.length" class="mb-3">
              <div class="text-subtitle-2 mb-2">最近更新记录</div>
              <div v-for="item in upgradeInfo.history" :key="item.version" class="text-caption mb-1">
                <strong>{{ item.version }}</strong>：{{ item.note }}
              </div>
            </div>
          </template>
          <div class="d-flex flex-wrap align-center ga-2 mt-2">
            <VBtn color="primary" variant="flat" :loading="upgradeInstalling" :disabled="upgradeBusy" @click="runUpgradePlugin">
              {{ upgradeInfo?.has_update ? `立即升级到 v${upgradeInfo.latest_version}` : '强制重新安装 GitHub 最新版' }}
            </VBtn>
            <VBtn variant="tonal" :loading="upgradeBusy" :disabled="upgradeInstalling" @click="checkPluginUpdate">重新检查</VBtn>
          </div>
          <div class="text-caption text-medium-emphasis mt-3">升级完成后插件会自动重载；如果界面有更新，请按 Ctrl+Shift+R 刷新浏览器页面。</div>
        </VCardText>
      </VCard>
    </VDialog>

    <VDialog v-model="catalogWallOpen" max-width="99vw" width="2200" scrollable>
      <VCard class="catalog-wall-dialog">
        <div class="px-4 py-3 border-b catalog-wall-header" style="flex-shrink: 0;">
          <div class="d-flex align-center justify-space-between ga-2 catalog-wall-toprow">
            <div class="d-flex flex-wrap align-center ga-2 min-w-0">
              <span class="text-h6 font-weight-bold catalog-wall-title">豆瓣电影片库海报墙</span>
              <VChip size="x-small" variant="tonal" color="primary">总 {{ catalogStats.total || 0 }}</VChip>
              <VChip size="x-small" variant="tonal" color="success" class="catalog-desktop-chip">已入库 {{ catalogStats.in_emby || 0 }}</VChip>
              <VChip size="x-small" variant="tonal" color="warning" class="catalog-desktop-chip">未入库 {{ catalogStats.not_in_emby || 0 }}</VChip>
            </div>
            <div class="d-flex align-center ga-1 flex-shrink-0">
              <VBtn size="x-small" variant="tonal" color="primary" class="catalog-mobile-toggle" @click="catalogMobileFiltersOpen = !catalogMobileFiltersOpen">
                {{ catalogMobileFiltersOpen ? '收起筛选 ▲' : '筛选/操作 ▾' }}
              </VBtn>
              <VBtn icon="mdi-close" variant="text" size="small" @click="catalogWallOpen = false" />
            </div>
          </div>
          <div class="catalog-mobile-pager mt-1">
            <span class="text-caption text-medium-emphasis">{{ catalogTotal }}部 · {{ catalogPage }}/{{ Math.max(1, Math.ceil(catalogTotal / catalogPageSize)) }}页</span>
            <div class="d-flex align-center ga-1">
              <VBtn size="x-small" variant="tonal" color="error" @click="dialog = 'suppressed'">不再推送({{ state.suppressed.length }})</VBtn>
              <VBtn v-if="catalogTotal > catalogPageSize" size="x-small" variant="tonal" :disabled="catalogBusy || catalogPage <= 1" @click="goCatalogPage(catalogPage - 1)">上页</VBtn>
              <VBtn v-if="catalogTotal > catalogPageSize" size="x-small" variant="tonal" :disabled="catalogBusy || catalogPage * catalogPageSize >= catalogTotal" @click="goCatalogPage(catalogPage + 1)">下页</VBtn>
            </div>
          </div>
          <div class="catalog-wall-controls" :class="{ 'catalog-mobile-open': catalogMobileFiltersOpen }">
            <div class="catalog-filter-grid mt-2 mb-2">
              <VTextField v-model="catalogFilter.year" label="年份" type="number" density="compact" hide-details @update:model-value="loadCatalog(true)" />
              <VSelect v-model="catalogFilter.country" :items="catalogCountries" item-title="title" item-value="value" label="地区" density="compact" hide-details @update:model-value="loadCatalog(true)" />
              <VSelect v-model="catalogFilter.genre" :items="catalogGenres" item-title="title" item-value="value" label="类型" density="compact" hide-details @update:model-value="loadCatalog(true)" />
              <VSelect v-model="catalogFilter.emby_filter" :items="catalogEmbyOptions" item-title="title" item-value="value" label="状态" density="compact" hide-details @update:model-value="loadCatalog(true)" />
              <VTextField v-model="catalogFilter.min_score" label="最低分" type="number" step="0.1" density="compact" hide-details @update:model-value="loadCatalog(true)" />
              <VSelect v-model="catalogFilter.sort_by" :items="catalogSortOptions" item-title="title" item-value="value" label="排序" density="compact" hide-details @update:model-value="loadCatalog(true)" />
              <VTextField v-model="catalogFilter.search" label="搜索片名 / 豆瓣 ID" prepend-inner-icon="mdi-magnify" clearable density="compact" hide-details class="catalog-search-input" @update:model-value="onCatalogSearchInput" />
            </div>
            <div class="d-flex flex-wrap align-center justify-space-between ga-2">
              <div class="d-flex flex-wrap align-center ga-2">
                <VBtn size="small" variant="tonal" :disabled="!catalogItems.some(i => !i.in_emby)" @click="selectCatalogPageUnowned">全选本页未入库</VBtn>
                <VBtn size="small" variant="text" :disabled="!catalogSelected.length" @click="catalogSelected = []">清空选择</VBtn>
                <VBtn size="small" color="success" variant="flat" :disabled="!catalogSelected.length" :loading="loading" @click="queueCatalogMovies(catalogSelected, false)">加入等候下载（{{ catalogSelected.length }} 部）</VBtn>
                <VBtn size="small" color="warning" variant="flat" :disabled="!catalogSelected.length" :loading="loading" @click="queueCatalogMovies(catalogSelected, true)">⚡ 插队优先下载（{{ catalogSelected.length }} 部）</VBtn>
                <VBtn size="small" variant="tonal" color="success" :loading="catalogBusyAction === 'sync_emby'" @click="syncCatalogEmby">{{ catalogBusyAction === 'sync_emby' ? '刷新中…' : '刷新媒体库标记' }}</VBtn>
                <VBtn size="small" variant="tonal" color="error" @click="dialog = 'suppressed'">不再推送列表（{{ state.suppressed.length }}）</VBtn>
              </div>
              <div class="d-flex align-center ga-2 catalog-desktop-pager">
                <span class="text-caption text-medium-emphasis">共匹配 {{ catalogTotal }} 部 · 第 {{ catalogPage }} / {{ Math.max(1, Math.ceil(catalogTotal / catalogPageSize)) }} 页</span>
                <VBtn v-if="catalogTotal > catalogPageSize" size="x-small" variant="tonal" :disabled="catalogBusy || catalogPage <= 1" @click="goCatalogPage(catalogPage - 1)">上一页</VBtn>
                <VBtn v-if="catalogTotal > catalogPageSize" size="x-small" variant="tonal" :disabled="catalogBusy || catalogPage * catalogPageSize >= catalogTotal" @click="goCatalogPage(catalogPage + 1)">下一页</VBtn>
              </div>
            </div>
          </div>
        </div>
        <VCardText ref="catalogWallBodyRef" class="pa-4 catalog-wall-body">
          <VAlert v-if="error" type="error" variant="tonal" density="compact" class="mb-3" closable @click:close="error = ''">{{ error }}</VAlert>
          <VAlert v-if="message" type="success" variant="tonal" density="compact" class="mb-3" closable @click:close="message = ''">{{ message }}</VAlert>
          <div v-if="catalogBusy && !catalogItems.length" class="text-center text-medium-emphasis pa-10">正在加载电影片库...</div>
          <div v-else-if="!catalogItems.length" class="text-center text-medium-emphasis pa-10">
            {{ catalogStats.total ? '当前筛选条件下暂无电影' : '本地电影库尚未拉取数据，请先在「电影片库」页面点击「开始拉取入库」' }}
          </div>
          <div v-else class="mp-poster-grid">
            <div v-for="item in catalogItems" :key="item.douban_id" class="mp-poster-card" :class="{ 'mp-poster-selected': catalogSelected.includes(String(item.douban_id)) }" @click="openCatalogDetail(item)">
              <img v-if="item.poster_path" :src="catalogPosterUrl(item.poster_path)" referrerpolicy="no-referrer" :alt="item.title" loading="lazy" class="mp-poster-img" />
              <div v-else class="mp-poster-empty">
                <VIcon icon="mdi-movie-open" size="34" />
                <span class="text-caption mt-1 px-2 text-center">{{ item.title || item.original_title }}</span>
              </div>
              <span class="mp-badge-left">{{ item.origin_country ? item.origin_country.split(',')[0] : '电影' }}</span>
              <span class="mp-badge-score" :title="`豆瓣 ${Number(item.vote_average || 0).toFixed(1)} 分 · ${item.vote_count || 0} 人评价`">{{ Number(item.vote_average || 0).toFixed(1) }}·{{ formatVotesShort(item.vote_count) }}</span>
              <span v-if="liveStatusLabel(item)" class="mp-status-pill" :class="`mp-status-${item.live_status}`">{{ liveStatusLabel(item) }}</span>
              <span v-if="item.in_emby" class="mp-emby-circle" title="已在媒体库入库">✓</span>
              <button v-else type="button" class="mp-select-circle" :class="{ active: catalogSelected.includes(String(item.douban_id)) }" :title="catalogSelected.includes(String(item.douban_id)) ? '取消勾选' : '勾选加入下载'" @click.stop="toggleCatalogSelect(item)">
                <span v-if="catalogSelected.includes(String(item.douban_id))">✓</span>
              </button>
              <div class="mp-poster-hover">
                <div class="mp-hover-year">{{ item.year || '未知年份' }}</div>
                <div class="mp-hover-title">{{ item.title || item.original_title }}</div>
                <div class="mp-hover-overview">{{ item.overview || '暂无简介' }}</div>
                <div class="mp-hover-actions">
                  <button type="button" class="mp-hover-btn" title="查看详情" @click.stop="openCatalogDetail(item)">🔍</button>
                  <button v-if="!item.in_emby" type="button" class="mp-hover-btn" title="加入等候下载" @click.stop="queueCatalogMovies([String(item.douban_id)], false)">⬇</button>
                  <button v-if="!item.in_emby" type="button" class="mp-hover-btn" title="插队优先下载" @click.stop="queueCatalogMovies([String(item.douban_id)], true)">⚡</button>
                  <button type="button" class="mp-hover-btn" title="不再推送" @click.stop="suppressCatalogMovie(item)">🚫</button>
                </div>
              </div>
            </div>
          </div>
          <div v-if="catalogTotal > catalogPageSize" class="d-flex align-center justify-end ga-2 mt-4">
            <VBtn size="small" variant="tonal" :disabled="catalogBusy || catalogPage <= 1" @click="goCatalogPage(catalogPage - 1)">上一页</VBtn>
            <span class="text-caption">第 {{ catalogPage }} / {{ Math.max(1, Math.ceil(catalogTotal / catalogPageSize)) }} 页</span>
            <VBtn size="small" variant="tonal" :disabled="catalogBusy || catalogPage * catalogPageSize >= catalogTotal" @click="goCatalogPage(catalogPage + 1)">下一页</VBtn>
          </div>
        </VCardText>
      </VCard>
    </VDialog>

    <VDialog v-model="catalogDetailOpen" max-width="640">
      <VCard v-if="catalogDetail" :title="`${catalogDetail.title || catalogDetail.original_title} (${catalogDetail.year || ''})`">
        <VDialogCloseBtn @click="catalogDetailOpen = false" />
        <VCardText>
          <VAlert v-if="error" type="error" variant="tonal" density="compact" class="mb-3" closable @click:close="error = ''">{{ error }}</VAlert>
          <VAlert v-if="message" type="success" variant="tonal" density="compact" class="mb-3" closable @click:close="message = ''">{{ message }}</VAlert>
          <div class="d-flex flex-wrap ga-4">
            <img v-if="catalogDetail.poster_path" :src="catalogPosterUrl(catalogDetail.poster_path)" referrerpolicy="no-referrer" style="width: 150px; border-radius: 10px; object-fit: cover;" />
            <div class="flex-1 min-w-0">
              <div class="d-flex flex-wrap align-center ga-2 mb-2">
                <VChip size="small" color="primary" variant="flat">★ {{ Number(catalogDetail.vote_average || 0).toFixed(1) }}（{{ catalogDetail.vote_count || 0 }} 人）</VChip>
                <VChip v-if="catalogDetail.in_emby" size="small" color="success" variant="flat">✓ 已在媒体库入库</VChip>
                <VChip v-else-if="catalogDetail.live_status === 'downloading'" size="small" color="info" variant="flat">正在下载</VChip>
                <VChip v-else-if="catalogDetail.live_status === 'queued'" size="small" color="primary" variant="flat">已在等候队列</VChip>
                <VChip v-else-if="catalogDetail.live_status === 'no_resource'" size="small" color="warning" variant="flat">暂无资源</VChip>
                <VChip v-else size="small" color="secondary" variant="tonal">未入库</VChip>
                <VChip v-if="catalogDetail.origin_country" size="small" variant="tonal">{{ catalogDetail.origin_country }}</VChip>
                <VChip v-if="catalogDetail.genres" size="small" variant="tonal">{{ catalogDetail.genres }}</VChip>
              </div>
              <div v-if="catalogDetail.original_title && catalogDetail.original_title !== catalogDetail.title" class="text-caption text-medium-emphasis mb-2">原名：{{ catalogDetail.original_title }}</div>
              <div class="text-body-2 mb-3" style="line-height: 1.6;">{{ catalogDetail.overview || '暂无简介' }}</div>
              <div class="d-flex flex-wrap ga-2">
                <VBtn v-if="!catalogDetail.in_emby" color="success" variant="flat" size="small" :loading="loading" @click="queueCatalogMovies([String(catalogDetail.douban_id)], false)">加入等候下载</VBtn>
                <VBtn v-if="!catalogDetail.in_emby" color="warning" variant="flat" size="small" :loading="loading" @click="queueCatalogMovies([String(catalogDetail.douban_id)], true)">⚡ 插队优先下载</VBtn>
                <VBtn color="error" variant="tonal" size="small" :loading="loading" @click="suppressCatalogMovie(catalogDetail)">不再推送</VBtn>
                <VBtn variant="tonal" size="small" :href="`https://movie.douban.com/subject/${catalogDetail.douban_id}/`" target="_blank" rel="noopener noreferrer">豆瓣页面</VBtn>
              </div>
            </div>
          </div>
        </VCardText>
      </VCard>
    </VDialog>
    <VDialog v-model="bucketRulesDialog" max-width="760">
      <VCard title="选片分组与排序（豆瓣规则）">
        <VDialogCloseBtn @click="bucketRulesDialog = false" />
        <VCardText>
          <div class="text-caption text-medium-emphasis mb-3">
            拖动卡片（或点击上下箭头）调整每轮搜片的先后顺序；每个分组的「最低豆瓣分」和「最低评价人数」完全独立生效，无隐藏保底门槛。
          </div>
          <div class="d-flex flex-column ga-3">
            <div
              v-for="(rule, idx) in bucketRulesForm"
              :key="rule.key"
              :draggable="dragHandleIdx === idx"
              class="pa-3 rounded-lg"
              style="border: 1px solid rgba(var(--v-border-color), 0.25); background: rgba(var(--v-theme-surface-variant), 0.14);"
              @dragstart="onBucketDragStart(idx)"
              @dragend="dragHandleIdx = -1; dragBucketIdx = -1"
              @dragover.prevent
              @drop.prevent="onBucketDrop(idx); dragHandleIdx = -1"
            >
              <div class="d-flex align-center justify-space-between flex-wrap ga-2 mb-2">
                <div class="d-flex align-center ga-2">
                  <span
                    class="d-inline-flex align-center pa-1 rounded"
                    style="cursor: grab;"
                    title="按住此处拖动调整顺序"
                    @mousedown="dragHandleIdx = idx"
                    @mouseup="dragHandleIdx = -1"
                  >
                    <VIcon icon="mdi-drag-vertical" size="20" class="text-medium-emphasis" />
                  </span>
                  <VChip size="x-small" color="primary" variant="tonal">#{{ idx + 1 }}</VChip>
                  <span class="text-subtitle-2 font-weight-bold">{{ rule.label }}</span>
                  <span class="text-caption text-medium-emphasis">{{ rule.desc }}</span>
                </div>
                <div class="d-flex align-center ga-1">
                  <VBtn icon="mdi-arrow-up" size="x-small" variant="text" :disabled="idx === 0" @click="moveBucketRule(idx, -1)" />
                  <VBtn icon="mdi-arrow-down" size="x-small" variant="text" :disabled="idx === bucketRulesForm.length - 1" @click="moveBucketRule(idx, 1)" />
                  <VSwitch v-model="rule.enabled" color="success" density="compact" hide-details class="ml-1" />
                </div>
              </div>
              <VRow dense>
                <VCol cols="4">
                  <VTextField v-model.number="rule.count" label="每轮分配（部）" type="number" :min="0" :max="100" density="compact" hide-details :disabled="!rule.enabled" />
                </VCol>
                <VCol cols="4">
                  <VTextField v-model.number="rule.min_score" label="最低豆瓣分" type="number" :min="0" :max="10" :step="0.1" density="compact" hide-details :disabled="!rule.enabled" />
                </VCol>
                <VCol cols="4">
                  <VTextField v-model.number="rule.min_votes" label="最低豆瓣评价人数" type="number" :min="0" :step="500" density="compact" hide-details :disabled="!rule.enabled" />
                </VCol>
              </VRow>
            </div>
          </div>
          <VAlert :type="bucketFormTotal > maxRoundBudget ? 'error' : 'info'" variant="tonal" density="compact" class="mt-3">
            当前各分组分配合计：<strong>{{ bucketFormTotal }} / {{ maxRoundBudget }} 部</strong>（每轮搜索/推送上限 {{ maxRoundBudget }} 部）
            <span v-if="bucketFormTotal > maxRoundBudget"> — 已超出每轮上限，请调小各组数量或点击「按上限自动分配」！</span>
          </VAlert>
          <div class="d-flex align-center justify-space-between flex-wrap ga-2 mt-3">
            <div class="d-flex flex-wrap ga-2">
              <VBtn variant="tonal" size="small" color="info" @click="autoAllocateBucketRules">按上限自动按比例分配（{{ maxRoundBudget }}部）</VBtn>
              <VBtn variant="tonal" size="small" @click="resetDefaultBucketRules">恢复推荐默认</VBtn>
            </div>
            <div class="d-flex ga-2">
              <VBtn variant="text" @click="bucketRulesDialog = false">取消</VBtn>
              <VBtn color="primary" variant="flat" :loading="loading" :disabled="bucketFormTotal > maxRoundBudget" @click="saveBucketRules">保存分组与排序</VBtn>
            </div>
          </div>
        </VCardText>
      </VCard>
    </VDialog>
    </template>
  </VContainer>
</template>

<style scoped>
.page-switcher { position: sticky; top: 0; z-index: 2; display: flex; align-items: center; justify-content: space-between; gap: 12px; border-bottom: 1px solid rgba(var(--v-theme-on-surface), .14); padding: 4px 0 12px; background: rgb(var(--v-theme-surface)); }
.page-switcher-tabs { display: flex; flex-wrap: wrap; gap: 8px; }
.page-version { flex-shrink: 0; }
.page-version-clickable { cursor: pointer; transition: transform .15s ease; }
.page-version-clickable:hover { transform: translateY(-1px); }
.page-panel { min-height: 0; padding-top: 8px; }
.active-download-dialog { min-height: min(720px, 78dvh); }
.history-dialog { width: min(75rem, calc(100vw - 48px)); height: min(84rem, calc(100dvh - 48px)); max-height: calc(100dvh - 48px); }
.history-dialog :deep(.v-card-text) { flex: 1 1 auto; min-height: 0; overflow-y: auto; }
.annual-status-row { row-gap: 8px; }
.status-grid {
  display: grid;
  grid-template-columns: repeat(7, minmax(0, 1fr));
  gap: 8px;
  align-items: stretch;
  margin-bottom: 12px !important;
}
.status-item { min-width: 0; }
.status-card {
  min-height: 118px;
  height: 100%;
  overflow: hidden;
  padding: 12px !important;
}
.status-card :deep(.v-field) { min-width: 0; }
.status-card .text-caption { line-height: 1.25; }
.disk-guard-item { grid-column: span 4; }
.disk-controls-grid {
  display: grid;
  grid-template-columns: auto 1.75fr 1.1fr 1.1fr;
  gap: 8px;
  align-items: center;
}
.disk-rule-text { margin-left: auto; opacity: .85; }
.settings-row {
  row-gap: 10px;
  margin-bottom: 10px !important;
}
.settings-row :deep(.v-input__details) {
  min-height: 28px;
  padding-top: 7px;
}
.telegram-settings-row { margin-bottom: 4px !important; }
.access-lock-card { max-width: 520px; }
.catalog-field { max-width: 195px; min-width: 145px; flex: 1 1 160px; }
.catalog-field-sm { max-width: 165px; min-width: 120px; flex: 1 1 130px; }
@media (max-width: 960px) {
  .status-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 8px;
  }
  .disk-guard-item { grid-column: 1 / -1; }
  .disk-controls-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .disk-rule-text { width: 100%; margin-left: 0; }
}
@media (max-width: 600px) {
  .status-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 6px;
  }
  .status-card {
    min-height: 92px;
    padding: 10px !important;
  }
  .disk-controls-grid { grid-template-columns: 1fr; }
  .catalog-field, .catalog-field-sm { max-width: 100%; flex: 1 1 calc(50% - 8px); }
  .catalog-wall-dialog { max-height: 96dvh !important; }
  .catalog-wall-header { padding: 8px 10px !important; max-height: 44dvh; overflow-y: auto; }
  .catalog-wall-body { padding: 10px !important; }
  .mp-poster-grid { grid-template-columns: repeat(3, minmax(0, 1fr)) !important; gap: 6px !important; }
}
.list-card { cursor: pointer; transition: border-color .2s, transform .2s; }
.list-card:hover { border-color: rgb(var(--v-theme-primary)); transform: translateY(-2px); }
.monthly-task-row { border: 1px solid rgba(var(--v-theme-on-surface), .14); border-radius: 10px; }
.monthly-year-select { width: 190px; max-width: 100%; flex: none; }
.year-option-badge { min-width: 125px; text-align: right; font-size: 12px; white-space: nowrap; }
.monthly-movie-list { border: 1px solid rgba(var(--v-theme-on-surface), .12); border-radius: 10px; overflow: hidden; }
.monthly-movie-row { display: grid; grid-template-columns: 28px 52px minmax(0, 1fr) 86px 200px; align-items: center; column-gap: 12px; min-height: 88px; padding: 8px 14px; border-bottom: 1px solid rgba(var(--v-theme-on-surface), .10); }
.monthly-row-check { width: 28px; min-width: 28px; justify-self: start; }
.monthly-row-check :deep(.v-selection-control) { min-width: 28px; width: 28px; }
.monthly-movie-row:last-child { border-bottom: 0; }
.monthly-movie-row:nth-child(even) { background: rgba(var(--v-theme-on-surface), .025); }
.monthly-row-poster { width: 52px; height: 72px; border-radius: 5px; overflow: hidden; justify-self: start; }
.monthly-row-poster-empty { height: 72px; display: flex; align-items: center; justify-content: center; background: rgba(var(--v-theme-on-surface), .08); }
.monthly-row-main { min-width: 0; flex: 1; }
.monthly-row-title { display: block; color: inherit; font-weight: 650; text-decoration: none; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.monthly-row-title:hover { color: rgb(var(--v-theme-primary)); }
.monthly-row-subtitle { margin-top: 3px; font-size: 12px; opacity: .65; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.monthly-resource-options { display: flex; flex-wrap: wrap; gap: 5px; margin-top: 7px; }
.monthly-resource-option { max-width: 100%; padding: 4px 7px; border: 1px solid rgba(var(--v-theme-on-surface), .18); border-radius: 6px; color: inherit; font-size: 11px; text-align: left; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.monthly-resource-active { color: rgb(var(--v-theme-primary)); border-color: rgb(var(--v-theme-primary)); background: rgba(var(--v-theme-primary), .12); }
.monthly-row-score { width: 86px; justify-self: start; text-align: left; font-weight: 600; }
.monthly-row-votes { display: block; font-size: 11px; font-weight: 400; opacity: .65; }
.monthly-row-status { width: max-content; max-width: 200px; justify-self: start; white-space: nowrap; }
@media (max-width: 600px) { .page-switcher { align-items: flex-start; } .page-switcher-tabs { gap: 4px; } .page-switcher-tabs :deep(.v-btn) { min-width: 0; padding: 0 8px; font-size: 12px; } .monthly-movie-row { grid-template-columns: 28px 44px minmax(0, 1fr); gap: 8px; padding: 8px; } .monthly-row-poster { width: 44px; height: 62px; } .monthly-row-score { grid-column: 3; width: auto; } .monthly-row-status { grid-column: 3; } .monthly-row-votes { display: none; } }
.catalog-wall-dialog { max-height: 90dvh; }
.mp-poster-grid { display: grid; grid-template-columns: repeat(14, minmax(0, 1fr)); gap: 8px; }
@media (max-width: 1600px) { .mp-poster-grid { grid-template-columns: repeat(11, minmax(0, 1fr)); } }
@media (max-width: 1200px) { .mp-poster-grid { grid-template-columns: repeat(8, minmax(0, 1fr)); } }
@media (max-width: 860px) { .mp-poster-grid { grid-template-columns: repeat(4, minmax(0, 1fr)); } }
@media (max-width: 540px) { .mp-poster-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
.mp-poster-card { position: relative; aspect-ratio: 2 / 3; border-radius: 10px; overflow: hidden; cursor: pointer; background: rgba(var(--v-theme-on-surface), .08); box-shadow: 0 4px 12px rgba(0, 0, 0, .28); transition: transform .2s ease, box-shadow .2s ease; }
.mp-poster-card:hover { transform: translateY(-4px) scale(1.02); box-shadow: 0 10px 24px rgba(0, 0, 0, .45); z-index: 2; }
.mp-poster-selected { outline: 2.5px solid #3b82f6; outline-offset: 2px; }
.mp-poster-img { width: 100%; height: 100%; object-fit: cover; display: block; }
.mp-poster-empty { width: 100%; height: 100%; display: flex; flex-direction: column; align-items: center; justify-content: center; opacity: .6; }
.mp-badge-left { position: absolute; left: 7px; top: 7px; padding: 1px 7px; border-radius: 999px; font-size: 11px; font-weight: 700; color: #fff; background: rgba(59, 130, 246, .88); backdrop-filter: blur(4px); z-index: 2; line-height: 1.5; }
.mp-badge-score { position: absolute; right: 30px; top: 7px; padding: 1px 5px; border-radius: 999px; font-size: 10px; white-space: nowrap; font-weight: 700; color: #fff; background: rgba(139, 92, 246, .92); backdrop-filter: blur(4px); z-index: 2; line-height: 1.5; }
.mp-emby-circle { position: absolute; right: 6px; top: 6px; width: 21px; height: 21px; border-radius: 50%; background: #22c55e; color: #fff; font-size: 12px; font-weight: 800; display: flex; align-items: center; justify-content: center; box-shadow: 0 1px 5px rgba(0, 0, 0, .5); border: 2px solid rgba(255, 255, 255, .95); z-index: 3; }
.mp-status-pill { position: absolute; left: 6px; bottom: 6px; padding: 1px 7px; border-radius: 999px; font-size: 10px; font-weight: 700; color: #fff; z-index: 3; line-height: 1.5; box-shadow: 0 1px 4px rgba(0,0,0,.45); }
.mp-status-downloading { background: rgba(14, 165, 233, .92); }
.mp-status-queued { background: rgba(99, 102, 241, .92); }
.mp-status-no_resource { background: rgba(245, 158, 11, .92); }
.mp-status-suppressed { background: rgba(239, 68, 68, .92); }
.mp-select-circle { position: absolute; right: 6px; top: 6px; width: 21px; height: 21px; border-radius: 50%; background: rgba(0, 0, 0, .45); color: #fff; font-size: 11px; font-weight: 700; display: flex; align-items: center; justify-content: center; border: 1.5px solid rgba(255, 255, 255, .75); cursor: pointer; padding: 0; z-index: 3; opacity: .75; transition: opacity .15s ease, background .15s ease; }
.mp-poster-card:hover .mp-select-circle, .mp-select-circle.active { opacity: 1; }
.mp-select-circle.active { background: #3b82f6; border-color: #fff; }
.mp-poster-hover { position: absolute; inset: 0; background: linear-gradient(180deg, rgba(15, 18, 28, .62) 0%, rgba(15, 18, 28, .88) 65%, rgba(15, 18, 28, .96) 100%); color: #fff; padding: 36px 10px 10px; display: flex; flex-direction: column; justify-content: flex-end; opacity: 0; transition: opacity .2s ease; z-index: 2; }
.mp-poster-card:hover .mp-poster-hover { opacity: 1; }
.mp-hover-year { font-size: 11px; opacity: .8; margin-bottom: 2px; }
.mp-hover-title { font-size: 13px; font-weight: 700; line-height: 1.3; margin-bottom: 5px; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
.mp-hover-overview { font-size: 11px; line-height: 1.45; opacity: .82; display: -webkit-box; -webkit-line-clamp: 3; -webkit-box-orient: vertical; overflow: hidden; margin-bottom: 8px; }
.mp-hover-actions { display: flex; align-items: center; justify-content: space-between; gap: 6px; border-top: 1px solid rgba(255, 255, 255, .14); padding-top: 6px; }
.mp-hover-btn { background: rgba(255, 255, 255, .14); border: 0; border-radius: 6px; color: #fff; padding: 3px 8px; font-size: 12px; cursor: pointer; transition: background .15s ease; }
.mp-hover-btn:hover { background: rgba(139, 92, 246, .85); }

.catalog-mobile-toggle { display: none; }
.catalog-mobile-pager { display: none; }
.catalog-filter-grid { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.catalog-filter-grid > * { flex: 0 1 145px; min-width: 110px; }
.catalog-filter-grid > .catalog-search-input { flex: 1 1 200px; min-width: 180px; }
@media (max-width: 768px) {
  .catalog-mobile-toggle { display: inline-flex !important; }
  .catalog-desktop-chip { display: none !important; }
  .catalog-desktop-pager { display: none !important; }
  .catalog-mobile-pager { display: flex !important; align-items: center; justify-content: space-between; gap: 6px; }
  .catalog-wall-title { font-size: 15px !important; line-height: 1.2 !important; }
  .catalog-wall-header { padding: 8px 10px !important; max-height: 55dvh; overflow-y: auto; }
  .catalog-wall-controls { display: none; }
  .catalog-wall-controls.catalog-mobile-open { display: block; }
  .catalog-filter-grid { display: grid !important; grid-template-columns: repeat(2, minmax(0, 1fr)) !important; gap: 6px !important; }
  .catalog-filter-grid > * { min-width: 0 !important; max-width: 100% !important; width: 100% !important; }
  .catalog-filter-grid > .catalog-search-input { grid-column: 1 / -1; }
  .mp-poster-grid { display: grid !important; grid-template-columns: repeat(3, minmax(0, 1fr)) !important; gap: 6px !important; }
  .mp-badge-left { left: 4px; top: 4px; padding: 0 5px; font-size: 10px; }
  .mp-badge-score { right: 26px; top: 4px; padding: 0 5px; font-size: 10px; }
  .mp-emby-circle, .mp-select-circle { right: 4px; top: 4px; width: 18px; height: 18px; font-size: 10px; }
}

.no-resource-table :deep(th) { white-space: nowrap !important; }
</style>