<template>
  <div>
    <div style="margin-bottom:12px; display:flex; gap:12px; align-items:center; flex-wrap:wrap">
      <el-input v-model="q" placeholder="按文件名搜索" clearable style="width:220px" @input="load" />
      <el-select v-model="library" clearable filterable placeholder="库（工作目录）"
                 style="width:260px" @change="load">
        <el-option v-for="d in libraryOptions" :key="d" :label="baseName(d)" :value="d" />
      </el-select>
      <el-select v-model="status" clearable placeholder="状态" style="width:130px" @change="load">
        <el-option v-for="s in ['done', 'pending', 'processing', 'failed', 'missing']"
                   :key="s" :label="s" :value="s" />
      </el-select>
      <span style="color:#909399">共 {{ total }} 个视频 · 点行在线播放</span>
    </div>

    <el-table :data="items" v-loading="loading" @row-click="open"
              style="cursor:pointer" size="large">
      <el-table-column label="视频" prop="filename" min-width="220" sortable />
      <el-table-column label="综合分" prop="final_score" width="110" sortable>
        <template #default="{ row }">
          <el-tag v-if="row.final_score != null" :type="scoreType(row.final_score)"
                  effect="dark">{{ row.final_score }}</el-tag>
          <span v-else style="color:#c0c4cc">未处理</span>
        </template>
      </el-table-column>
      <el-table-column label="基础分" prop="base_final" width="100" sortable />
      <el-table-column label="个性化分" prop="personalized_final" width="110" sortable />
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
    </el-table>

    <el-pagination style="margin-top:14px; justify-content:flex-end"
      layout="prev, pager, next, sizes, total"
      :total="total" v-model:current-page="page" v-model:page-size="pageSize"
      :page-sizes="[20, 50, 100]" @current-change="load" @size-change="load" />

    <el-dialog v-model="player.open" :title="player.title" width="860px" @close="closePlayer">
      <div v-if="player.mode" style="margin-bottom:8px">
        <el-tag v-if="player.mode === 'direct'" type="success" effect="plain">直出播放</el-tag>
        <el-tag v-else-if="player.mode === 'remux'" type="primary" effect="plain">重封装播放（秒开）</el-tag>
        <el-tag v-else-if="player.mode === 'transcode'" type="warning" effect="plain">
          转码播放中，首次加载稍慢
        </el-tag>
      </div>
      <video v-if="player.src" :src="player.src" controls autoplay
             @error="onVideoError"
             style="width:100%; max-height:70vh; background:#000"></video>
    </el-dialog>
  </div>
</template>

<script setup>
import { computed, onMounted, reactive, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { api, errText } from '../api'

const items = ref([])
const total = ref(0)
const loading = ref(false)
const q = ref('')
const library = ref('')
const status = ref('')
const page = ref(1)
const pageSize = ref(20)
const player = reactive({ open: false, src: '', title: '', mode: '' })
const workdirs = ref([])
const dbLibraries = ref([])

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

async function load() {
  loading.value = true
  try {
    const r = await api.get('/videos', {
      params: { page: page.value, page_size: pageSize.value, q: q.value || undefined,
                library: library.value || undefined,
                status: status.value || undefined, sort: 'final_score', order: 'desc' }
    })
    items.value = r.data.items
    total.value = r.data.total
  } catch (e) {
    ElMessage.error(errText(e))
  } finally {
    loading.value = false
  }
}

async function open(row) {
  player.title = row.filename
  player.mode = row.stream_mode || ''
  // R4(ADR-020)：stream URL 由后端统一下发；媒体请求交给浏览器原生 <video>，
  // 不再用 axios 探测（baseURL 双前缀曾把探测打成 /api/api/... → 404）
  player.src = row.stream_url || `/api/videos/${row.id}/stream`
  player.open = true
  if (player.mode === 'unsupported') {
    ElMessage.warning('该视频编码/格式不支持在线播放（容器探测失败或转码已关闭）')
    closePlayer()
  }
}

function onVideoError(e) {
  const code = e?.target?.error?.code
  const reason = code === 4 ? '源文件不存在或不可读'
    : code === 3 ? '解码失败（编码不支持）' : '未知错误'
  ElMessage.error(`视频播放失败：${reason}`)
  closePlayer()
}

function closePlayer() {
  player.open = false
  player.src = ''
  player.mode = ''
}

onMounted(() => { loadLibraries(); load() })
</script>
