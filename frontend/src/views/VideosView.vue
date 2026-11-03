<template>
  <div class="videos-workspace">
    <div class="surface library-filters">
      <label class="toolbar-field"><span class="field-label">文件名搜索</span><el-input v-model="q" placeholder="搜索视频文件名…" aria-label="按文件名搜索" clearable @input="queueSearch"><template #prefix><AppIcon name="analyze" /></template></el-input></label>
      <label class="toolbar-field"><span class="field-label">库 / 目录</span><el-select v-model="library" clearable filterable allow-create default-first-option placeholder="选择库或输入目录筛选" aria-label="库或目录筛选" @change="applyFilter"><el-option v-for="d in libraryOptions" :key="d" :label="baseName(d)" :value="d" /></el-select></label>
      <label class="toolbar-field"><span class="field-label">处理状态</span><el-select v-model="status" clearable placeholder="全部状态" aria-label="处理状态" @change="applyFilter"><el-option v-for="s in ['done', 'pending', 'processing', 'failed', 'missing']" :key="s" :label="s" :value="s" /></el-select></label>
      <div class="library-total"><AppIcon name="videos" /><div><span>视频总数</span><strong>{{ total.toLocaleString() }}</strong></div></div>
    </div>

    <!-- 桌面：表格 -->
    <el-table v-if="!ui.isMobile" :data="items" v-loading="loading" @row-click="open" @sort-change="sortChanged"
              :default-sort="{ prop: 'final_score', order: 'descending' }"
              style="cursor:pointer" size="large">
      <el-table-column label="视频" prop="filename" min-width="220" sortable="custom">
        <template #default="{ row }">
          <el-tooltip :content="row.path" placement="top" :show-after="300">
            <div class="library-filename"><span class="file-type-icon"><AppIcon name="videos" /></span><span>{{ row.filename }}</span></div>
          </el-tooltip>
        </template>
      </el-table-column>
      <el-table-column label="综合分" prop="final_score" width="110" sortable="custom">
        <template #default="{ row }">
          <el-tag v-if="row.final_score != null" :type="scoreType(row.final_score)"
                  effect="dark">{{ row.final_score }}</el-tag>
          <span v-else style="color:#c0c4cc">{{ row.score_status === 'pending' ? '个人评分待就绪' : '暂无评分' }}</span>
        </template>
      </el-table-column>
      <el-table-column label="基础分" prop="base_final" width="100" sortable="custom" />
      <el-table-column label="面容偏好均分" prop="personalized_final" width="125" sortable="custom" />
      <el-table-column label="分数来源" prop="score_source" width="150" show-overflow-tooltip />
      <el-table-column label="面容数" prop="identity_count" width="90" />
      <el-table-column label="状态" prop="status" width="100">
        <template #default="{ row }">
          <el-tag :type="row.status === 'done' ? 'success' : row.status === 'failed' ? 'danger' : 'info'"
                  effect="plain">{{ row.status }}</el-tag>
        </template>
      </el-table-column>
      <el-table-column label="时长" prop="duration_sec" width="80">
        <template #default="{ row }">{{ row.duration_sec ? Math.round(row.duration_sec) + 's' : '—' }}</template>
      </el-table-column>
      <el-table-column label="播放" prop="stream_mode" width="90">
        <template #default="{ row }">
          <el-tag v-if="row.stream_mode === 'direct'" type="success" effect="plain">直出</el-tag>
          <el-tag v-else-if="row.stream_mode === 'remux'" type="primary" effect="plain">重封装</el-tag>
          <el-tag v-else-if="row.stream_mode === 'transcode'" type="warning" effect="plain">转码</el-tag>
          <el-tag v-else type="info" effect="plain">不支持</el-tag>
        </template>
      </el-table-column>
      <el-table-column label="面容评分" width="180" fixed="right">
        <template #default="{ row }">
          <el-button size="small" @click.stop="openFaces(row)">面容评分</el-button>
        </template>
      </el-table-column>
    </el-table>

    <!-- R6 移动端：卡片列表（表格在窄屏无法用） -->
    <div v-else v-loading="loading" class="video-cards">
      <el-empty v-if="!items.length && !loading" description="没有视频" :image-size="60" />
      <el-card v-for="row in items" :key="row.id" shadow="hover" class="video-card"
               @click="open(row)">
        <div class="video-card-title"><AppIcon name="videos" />{{ row.filename }}</div>
        <div class="video-card-tags">
          <el-tag v-if="row.final_score != null" :type="scoreType(row.final_score)" effect="dark">
            综合 {{ row.final_score }}
          </el-tag>
          <el-tag v-if="row.base_final != null" type="info" effect="plain">基础 {{ row.base_final }}</el-tag>
          <el-tag v-if="row.personalized_final != null" type="warning" effect="plain">面容偏好均分 {{ row.personalized_final }}</el-tag>
          <el-tag v-if="row.score_status === 'pending'" type="info" effect="plain">个人评分待就绪</el-tag>
          <el-tag v-if="row.score_source" type="info" effect="plain">来源 {{ row.score_source }}</el-tag>
          <el-tag :type="row.status === 'done' ? 'success' : row.status === 'failed' ? 'danger' : 'info'" effect="plain">
            {{ row.status }}
          </el-tag>
          <el-tag v-if="row.duration_sec" type="info" effect="plain">{{ Math.round(row.duration_sec) }}s</el-tag>
          <el-tag v-if="row.stream_mode === 'direct'" type="success" effect="plain">直出</el-tag>
          <el-tag v-else-if="row.stream_mode === 'remux'" type="primary" effect="plain">重封装</el-tag>
          <el-tag v-else-if="row.stream_mode === 'transcode'" type="warning" effect="plain">转码</el-tag>
        </div>
        <div class="video-card-actions" @click.stop>
          <el-button size="small" @click="openFaces(row)">面容评分</el-button>
        </div>
      </el-card>
    </div>

    <!-- R10：移动端收窄布局（prev/pager/next），总数已在筛选行展示。组件库
         .el-pagination 默认不换行，"sizes+total" 在窄屏必然把文档撑宽——页面
         变得可横向拖动，fixed 定位的底部 TabBar 随之显示不全（用户报障）。 -->
    <el-pagination :style="ui.isMobile ? 'margin-top:14px; justify-content:center' : 'margin-top:14px; justify-content:flex-end'"
      :layout="ui.isMobile ? 'prev, pager, next' : 'prev, pager, next, sizes, total'"
      :pager-count="ui.isMobile ? 5 : 7" :small="ui.isMobile"
      :total="total" v-model:current-page="page" v-model:page-size="pageSize"
      :page-sizes="[20, 50, 100]" @current-change="load" @size-change="load" />

    <PlayerDialog ref="playerRef" />
    <FaceRatingDrawer ref="faceDrawerRef" :video="faceDrawerVideo" />
  </div>
</template>

<script setup>
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { api, errText } from '../api'
import { ui } from '../ui'
import PlayerDialog from '../components/PlayerDialog.vue'
import FaceRatingDrawer from '../components/FaceRatingDrawer.vue'

const items = ref([])
const total = ref(0)
const loading = ref(false)
const q = ref('')
const library = ref('')
const status = ref('')
const page = ref(1)
const pageSize = ref(20)
const playerRef = ref(null)
const workdirs = ref([])
const dbLibraries = ref([])
const faceDrawerVideo = ref(null)
const faceDrawerRef = ref(null)
let searchTimer = null
let requestSeq = 0

// 库下拉 = 当前工作目录 ∪ DB 中历史库（删除库后历史视频仍可筛）
const libraryOptions = computed(() => {
  const set = new Set([...workdirs.value, ...dbLibraries.value])
  return [...set]
})

function baseName(p) {
  if (!p) return ''
  const parts = String(p).replace(/\\/g, '/').split('/').filter(Boolean)
  return parts[parts.length - 1] || p
}

function scoreType(s) {
  return s >= 70 ? 'success' : s >= 40 ? 'warning' : 'info'
}

async function loadLibraries() {
  try {
    workdirs.value = (await api.get('/workdirs')).data.workdirs || []
  } catch { /* 忽略 */ }
  try {
    dbLibraries.value = (await api.get('/videos/libraries')).data.libraries || []
  } catch { /* 忽略 */ }
}

const sortField = ref('final_score')
const sortOrder = ref('desc')
function sortChanged({ prop, order }) {
  sortField.value = order ? prop : 'final_score'
  sortOrder.value = order === 'ascending' ? 'asc' : 'desc'
  page.value = 1
  load()
}

async function load() {
  const seq = ++requestSeq
  loading.value = true
  try {
    const r = await api.get('/videos', {
      params: { page: page.value, page_size: pageSize.value, q: q.value || undefined,
                library: library.value || undefined,
                status: status.value || undefined, sort: sortField.value, order: sortOrder.value }
    })
    if (seq !== requestSeq) return
    items.value = r.data.items
    total.value = r.data.total
  } catch (e) {
    if (seq === requestSeq) ElMessage.error(errText(e))
  } finally {
    if (seq === requestSeq) loading.value = false
  }
}

function queueSearch() {
  if (searchTimer) clearTimeout(searchTimer)
  searchTimer = setTimeout(() => {
    searchTimer = null
    page.value = 1
    load()
  }, 300)
}

function cancelSearch() {
  if (searchTimer) {
    clearTimeout(searchTimer)
    searchTimer = null
  }
  requestSeq += 1
}

function applyFilter() {
  cancelSearch()
  page.value = 1
  load()
}

function open(row) {
  if (row.status === 'missing' || row.stream_mode === 'missing') {
    ElMessage.warning('源文件不存在：该视频是历史开发种子/已移除文件，不能播放')
    return
  }
  if (row.stream_mode === 'unsupported') {
    ElMessage.warning('该视频编码/格式不支持在线播放（容器探测失败或转码已关闭）')
    return
  }
  // R5.2：播放器统一为 PlayerDialog（ArtPlayer 内核，评分/对比页共用）
  // R8：hls_url 一并下发，移动端播放器据此走 HLS 会话传输
  // R10：duration（DB 实测时长）一并下发——HLS event 流/渐进 fMP4 的
  // video.duration 只有已缓冲部分，播放器据此把进度条总长钉在真实时长上
  playerRef.value?.open({ title: row.filename, stream_url: row.stream_url,
                          hls_url: row.hls_url, stream_mode: row.stream_mode,
                          duration: row.duration_sec })
}

function openFaces(row) {
  faceDrawerVideo.value = row
  faceDrawerRef.value?.open()
}

onMounted(() => { loadLibraries(); load() })
onUnmounted(cancelSearch)
</script>

<style>
/* R6 移动端：视频卡片列表 */
.video-cards { display: flex; flex-direction: column; gap: 8px; min-height: 120px; }
.video-card { --el-card-padding: 10px 12px; cursor: pointer; }
.video-card-title {
  font-size: 14px; font-weight: 600; color: #303133;
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.video-card-tags { margin-top: 6px; display: flex; gap: 6px; flex-wrap: wrap; }
.video-card-actions { margin-top: 8px; display: flex; gap: 6px; flex-wrap: wrap; }
.video-card-actions .el-button + .el-button { margin-left: 0; }
@media (max-width: 768px) {
  .video-card-actions .el-button { width: 100%; }
}
</style>
