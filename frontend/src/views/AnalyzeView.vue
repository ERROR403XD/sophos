<template>
  <div class="analyze-workspace">
    <el-card class="upload-panel" shadow="never" style="margin-bottom:16px">
      <template #header><span class="card-heading"><AppIcon name="upload" />上传视频 / 图片</span></template>
      <el-upload drag :show-file-list="false" :http-request="doUpload"
                 accept="video/*,image/*,.mkv,.mp4,.avi,.mov,.ts,.wmv,.flv,.webm,.jpg,.jpeg,.png,.webp,.bmp"
                 :disabled="!!running">
        <div class="upload-content"><AppIcon name="upload" />
          <div style="font-size:14px">拖拽或选择文件</div>
        </div>
      </el-upload>
      <el-progress v-if="uploadPct > 0 && uploadPct < 100" :percentage="uploadPct"
                   style="margin-top:10px" />
    </el-card>

    <el-card class="inbox-panel" shadow="never" style="margin-bottom:16px">
      <template #header>
        <div style="display:flex; justify-content:space-between; align-items:center">
          <span>投放目录</span>
          <el-button size="small" @click="loadInbox">刷新</el-button>
        </div>
      </template>
      <el-empty v-if="!inbox.length" description="data/inbox/ 为空" :image-size="60" />
      <div v-else class="analysis-row-list">
        <div v-for="f in inbox" :key="f.filename" class="analysis-row-item">
          <div class="analysis-row-name">
            {{ f.filename }} <span style="color:#c0c4cc">（{{ fmtSize(f.size_bytes) }}）</span>
          </div>
          <el-button size="small" type="primary" :disabled="!!running"
                     @click="startAnalysis(f.filename)">分析</el-button>
        </div>
      </div>
    </el-card>

    <el-card class="analysis-progress-panel" v-if="running" shadow="never" style="margin-bottom:16px">
      <template #header>分析中</template>
      <el-progress :percentage="jobPct" :indeterminate="!running.total" :duration="2" />
      <div style="margin-top:6px; color:#909399; font-size:13px">
        抽帧并识别面容中…{{ running.total ? `（${running.done} / ${running.total} 帧）` : '' }}
      </div>
    </el-card>

    <el-card class="analysis-result-panel" v-if="result" shadow="never" style="margin-bottom:16px">
      <template #header>
        <div style="display:flex; justify-content:space-between; align-items:center; gap:8px">
          <span style="overflow:hidden; text-overflow:ellipsis; white-space:nowrap">分析结果 · {{ result.filename }}</span>
          <div style="flex-shrink:0">
            <el-button size="small" type="danger" plain @click="removeResult(result.token)">删除</el-button>
            <el-button size="small" @click="result = null">关闭</el-button>
          </div>
        </div>
      </template>
      <div style="display:flex; gap:14px; align-items:center; flex-wrap:wrap; margin-bottom:12px">
        <el-tag type="warning" effect="dark" size="large" style="font-size:16px">
          综合分 {{ result.final_score ?? '—' }}
        </el-tag>
        <el-tag type="info" effect="plain">最高 {{ result.max_score ?? '—' }}</el-tag>
        <el-tag type="info" effect="plain">面容 {{ result.n_faces }}</el-tag>
        <el-tag v-if="result.media_type === 'image'" type="info" effect="plain">图片</el-tag>
        <template v-else>
          <el-tag v-if="result.duration_sec" type="info" effect="plain">
            时长 {{ Math.round(result.duration_sec) }}s
          </el-tag>
          <el-tag type="info" effect="plain">抽样 {{ result.n_frames }} 帧</el-tag>
        </template>
      </div>
      <el-empty v-if="!result.faces.length" description="未检测到有效面容" :image-size="60" />
      <div v-else class="face-grid">
        <div v-for="f in result.faces" :key="f.index" class="face-item">
          <img v-if="f.thumb" :src="f.thumb" loading="lazy" alt="" />
          <div class="face-meta">
            <el-tag size="small" :type="f.score >= 70 ? 'success' : f.score >= 40 ? 'warning' : 'info'"
                    effect="dark">{{ f.score ?? '—' }}</el-tag>
            <span v-if="result.media_type !== 'image'" style="color:#909399; font-size:12px">
              {{ fmtTime(f.timestamp_sec) }}
            </span>
          </div>
          <div class="score-row">
            <el-button v-for="n in 10" :key="n" size="small"
                       :disabled="ratingFace === f"
                       @click="rateFace(f, n)">{{ n }}</el-button>
          </div>
          <div class="thumb-row">
            <el-button size="small" type="success"
                       :disabled="ratingFace === f"
                       @click="rateFace(f, 'up')">👍</el-button>
            <el-button size="small" type="danger"
                       :disabled="ratingFace === f"
                       @click="rateFace(f, 'down')">👎</el-button>
          </div>
        </div>
      </div>
    </el-card>

    <el-card class="analysis-history-panel" shadow="never">
      <template #header>
        <div style="display:flex; justify-content:space-between; align-items:center">
          <span>历史分析</span>
          <el-button size="small" @click="loadHistory">刷新</el-button>
        </div>
      </template>
      <el-empty v-if="!history.length" description="暂无分析记录" :image-size="60" />
      <div v-else class="analysis-row-list">
        <div v-for="h in history" :key="h.token" class="analysis-row-item">
          <div class="analysis-row-name">
            {{ h.filename }}
            <el-tag v-if="h.media_type === 'image'" size="small" type="info" effect="plain"
                    style="margin-left:4px">图片</el-tag>
            <div style="color:#c0c4cc; font-size:12px">
              综合 {{ h.final_score ?? '—' }} · 面容 {{ h.n_faces }} · {{ h.created_at }}
            </div>
          </div>
          <div style="flex-shrink:0">
            <el-button size="small" @click="viewResult(h.token)">查看</el-button>
            <el-button size="small" type="danger" plain @click="removeResult(h.token)">删除</el-button>
          </div>
        </div>
      </div>
    </el-card>
  </div>
</template>

<script setup>
// R6.3：外部视频一次性分析（不上视频库/面容库）。
// 双通道：页面拖拽上传（POST /api/analyze/upload 流式落盘）或直接拷文件到
// 投放目录 data/inbox/（Docker 部署即挂载卷 ./data/inbox）。
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { api, errText } from '../api'

const inbox = ref([])
const history = ref([])
const result = ref(null)
const uploadPct = ref(0)
const running = ref(null)  // { id, done, total, status }
const ratingFace = ref(null)
let timer = null

const jobPct = computed(() => (running.value && running.value.total
  ? Math.round(100 * running.value.done / running.value.total) : 0))

function fmtSize(n) {
  return n >= 1e9 ? (n / 1e9).toFixed(1) + ' GB'
    : n >= 1e6 ? (n / 1e6).toFixed(0) + ' MB' : (n / 1e3).toFixed(0) + ' KB'
}

function fmtTime(sec) {
  if (sec == null) return '—'
  const m = Math.floor(sec / 60), s = Math.floor(sec % 60)
  return `${m}:${String(s).padStart(2, '0')}`
}

async function loadInbox() {
  try { inbox.value = (await api.get('/analyze/inbox')).data.items }
  catch (e) { ElMessage.error(errText(e)) }
}

async function loadHistory() {
  try { history.value = (await api.get('/analyze/list')).data.items }
  catch { /* 忽略 */ }
}

async function restoreRunningJob() {
  try {
    const r = await api.get('/jobs', { params: { active: true, limit: 20 } })
    const job = r.data.items.find(item => item.type === 'analyze'
      && (item.status === 'queued' || item.status === 'running'))
    if (job) {
      running.value = { id: job.id, done: job.done, total: job.total,
                        status: job.status }
    }
  } catch { /* 历史任务不可恢复时保留空态 */ }
}

async function doUpload({ file }) {
  uploadPct.value = 1
  const fd = new FormData()
  fd.append('file', file)
  try {
    const r = await api.post('/analyze/upload', fd, {
      headers: { 'Content-Type': 'multipart/form-data' },
      timeout: 0,  // 大文件上传不限时
      onUploadProgress: (e) => { if (e.total) uploadPct.value = Math.max(1, Math.round(100 * e.loaded / e.total)) },
    })
    uploadPct.value = 0
    ElMessage.success('上传完成，开始分析')
    await startAnalysis(r.data.filename)
    await loadInbox()
  } catch (e) {
    uploadPct.value = 0
    ElMessage.error(errText(e))
  }
}

async function startAnalysis(filename) {
  try {
    const r = await api.post('/analyze/start', { filename })
    running.value = { id: r.data.job.id, done: 0, total: 0, status: r.data.job.status }
    ElMessage.success(`分析任务 #${r.data.job.id} 已提交`)
    pollOnce()
  } catch (e) { ElMessage.error(errText(e)) }
}

async function pollOnce() {
  if (!running.value) return
  try {
    const b = (await api.get(`/jobs/${running.value.id}`)).data
    running.value = { id: b.id, done: b.done, total: b.total, status: b.status }
    if (b.status === 'done') {
      const token = b.result?.token
      running.value = null
      await loadHistory()
      if (token) await viewResult(token)
    } else if (b.status === 'failed') {
      ElMessage.error((b.error || '分析失败').slice(0, 160))
      running.value = null
    } else if (b.status === 'cancelled' || b.status === 'paused') {
      running.value = null
    }
  } catch { /* 下个周期重试 */ }
}

async function viewResult(token) {
  try { result.value = (await api.get(`/analyze/${token}`)).data }
  catch (e) { ElMessage.error(errText(e)) }
}

async function rateFace(face, value) {
  ratingFace.value = face
  try {
    const response = await api.post(
      `/analyze/${result.value.token}/face_${face.index}/rating`,
      { type: typeof value === 'number' ? 'score' : 'thumbs', value })
    face.my_rating = response.data.my_rating
    ElMessage.success(typeof value === 'number' ? `已评分 ${value} 分` :
                      value === 'up' ? '已好评' : '已差评')
  } catch (e) {
    ElMessage.error(errText(e))
  } finally {
    ratingFace.value = null
  }
}

async function removeResult(token) {
  try {
    await api.delete(`/analyze/${token}`)
    if (result.value?.token === token) result.value = null
    await loadHistory()
    await loadInbox()
  } catch (e) { ElMessage.error(errText(e)) }
}

onMounted(async () => {
  await Promise.all([loadInbox(), loadHistory(), restoreRunningJob()])
  timer = setInterval(pollOnce, 2000)
})
onUnmounted(() => clearInterval(timer))
</script>

<style scoped>
/* R6.3 分析页：待分析行列表 + 结果面容网格（自适应列数） */
.analysis-row-list { display: flex; flex-direction: column; gap: 8px; }
.analysis-row-item {
  display: flex; justify-content: space-between; align-items: center; gap: 10px;
  padding: 8px 10px; border: 1px solid #ebeef5; border-radius: 6px;
}
.analysis-row-name { font-size: 13px; color: #303133; word-break: break-all; min-width: 0; }
.face-grid {
  display: grid; grid-template-columns: repeat(auto-fill, minmax(140px, 1fr)); gap: 10px;
}
.face-item img {
  width: 100%; display: block; border-radius: 8px; background: #f5f7fa; aspect-ratio: 3/4; object-fit: cover;
}
.face-meta { margin-top: 4px; display: flex; align-items: center; justify-content: space-between; gap: 6px; }
.score-row { margin-top: 8px; display: grid; grid-template-columns: repeat(5, 1fr); gap: 4px; }
.score-row .el-button { margin-left: 0; padding: 5px 0; width: 100%; }
.thumb-row { margin-top: 8px; display: flex; gap: 6px; }
.thumb-row .el-button { flex: 1; margin-left: 0; }
</style>
