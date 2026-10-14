<template>
  <div class="shadow-page">
    <el-card shadow="never">
      <template #header>
        <div class="header">
          <span>提取对照</span>
          <el-button size="small" :loading="loading" @click="load">刷新</el-button>
        </div>
      </template>
      <div class="toolbar"><span class="field-label">随机数量</span>
        <el-input-number v-model="randomCount" :min="1" :max="20" controls-position="right" />
        <el-button type="primary" :disabled="starting" :loading="starting"
                   @click="startRandom">随机生成</el-button>
        <el-button :disabled="scoring || !latestReadyRun" :loading="scoring"
                   @click="scoreLatest">生成基础分</el-button>
        <el-checkbox v-model="onlyLatestPerVideo">每视频仅最新</el-checkbox>
      </div>
    </el-card>

    <el-card v-for="run in visibleRuns" :key="run.id" shadow="never" class="run-card">
      <template #header>
        <div class="header">
          <span>Run #{{ run.id }} · 视频 #{{ run.video_id }}</span>
          <el-tag size="small" effect="plain">{{ run.status }}</el-tag>
        </div>
      </template>
      <el-descriptions :column="ui.isMobile ? 1 : 3" size="small" border>
        <el-descriptions-item label="当前面容">{{ run.current_identity_count }}</el-descriptions-item>
        <el-descriptions-item label="Shadow 面容">{{ run.shadow_identities?.length ?? '—' }}</el-descriptions-item>
        <el-descriptions-item label="观察帧">{{ run.result?.observations ?? '—' }}</el-descriptions-item>
      </el-descriptions>
      <div v-if="run.error" class="error">{{ run.error }}</div>
      <div v-if="run.status === 'building'" class="hint">任务队列执行中</div>
      <div v-if="run.status === 'ready' && !run.shadow_identities?.length" class="hint">
        {{ shadowEmptyReason(run) }}
      </div>
      <div class="shadow-comparison"><section><div class="group-title">当前提取</div>
      <div class="images">
        <figure v-for="item in run.current_representatives" :key="`c-${item.id}`"
                @click="openPreview(`/api/thumbs/${item.id}.jpg`)">
          <img :src="`/api/thumbs/${item.id}.jpg`" loading="lazy" alt="" />
          <figcaption>当前 #{{ item.id }}</figcaption>
        </figure>
        <div v-if="!run.current_representatives?.length" class="empty wide">当前提取没有面容</div>
      </div>
      </section><section><div class="group-title">Shadow 提取</div>
      <div class="images">
        <figure v-for="item in run.shadow_identities" :key="`s-${item.id}`"
                @click="openPreview(item.thumb && `/api/shadow/runs/${run.id}/observations/${item.observation_id}.jpg`)">
          <img v-if="item.thumb" :src="`/api/shadow/runs/${run.id}/observations/${item.observation_id}.jpg`" loading="lazy" alt="" />
          <div v-else class="empty">无图</div>
          <figcaption>Shadow #{{ item.id }} · {{ item.status }}</figcaption>
          <figcaption v-if="scoreMap(run, item.id)" class="score">{{ scoreMap(run, item.id) }}</figcaption>
        </figure>
        <div v-if="!run.shadow_identities?.length" class="empty wide">Shadow 提取没有面容</div>
      </div>
      </section></div>
    </el-card>
  </div>
  <el-image-viewer v-if="previewUrl" :url-list="[previewUrl]" hide-on-click-modal
                   @close="previewUrl = null" />
</template>

<script setup>
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { api, errText } from '../api'
import { ui } from '../ui'

const runs = ref([])
const randomCount = ref(1)
const onlyLatestPerVideo = ref(true)
const loading = ref(false)
const starting = ref(false)
const scoring = ref(false)
const previewUrl = ref(null)
let timer = null
const latestReadyRun = computed(() => runs.value.find(
  run => run.status === 'ready' && run.shadow_identities?.length))

async function load() {
  loading.value = true
  try { runs.value = (await api.get('/shadow/runs', { params: { limit: 20 } })).data.items }
  catch (e) { ElMessage.error(errText(e)) }
  finally { loading.value = false }
}

const visibleRuns = computed(() => {
  if (!onlyLatestPerVideo.value) return runs.value
  const seen = new Set()
  return runs.value.filter(run => {
    if (seen.has(run.video_id)) return false
    seen.add(run.video_id)
    return true
  })
})

async function startRandom() {
  starting.value = true
  try {
    const r = await api.post('/shadow/start-random', { count: randomCount.value })
    const videoIds = r.data.runs.map(run => run.video_id)
    ElMessage.success(`已随机轮换选中视频 #${videoIds.join('、#')}`)
    await load()
  } catch (e) { ElMessage.error(errText(e)) }
  finally { starting.value = false }
}

async function scoreLatest() {
  const run = latestReadyRun.value
  if (!run) return
  scoring.value = true
  try {
    const response = await api.post(`/shadow/${run.id}/score`)
    ElMessage.success(`基础分任务 #${response.data.job.id} 已提交`)
  } catch (e) { ElMessage.error(errText(e)) }
  finally { scoring.value = false }
}

function scoreMap(run, identityId) {
  const row = run.score_run?.identities?.find(item => item.identity_id === identityId)
  return row ? `基础 ${row.score.toFixed(1)} · ${row.observation_count}帧` : ''
}

function openPreview(url) {
  if (url) previewUrl.value = url
}

function shadowEmptyReason(run) {
  const result = run.result || {}
  if (!result.observations) {
    return '常规采样与宽松复检都没有检测到完整人脸；若画面本身有人脸，可能是过暗/过小/严重遮挡或检测模型漏检。'
  }
  if (result.rescued_groups) {
    return '性别门控曾拒绝全部候选，本次已按主提取保底规则保留 1 组待复查面容。'
  }
  if (result.gender_rejected_groups) {
    return `采样到 ${result.observations} 个候选，但性别门控拒绝了 ${result.gender_rejected_groups} 组；纯男性或两票不足的内容应保持 0。`
  }
  return `采样到 ${result.observations} 个候选，但聚类/正脸代表门控未形成可入库身份；当前主提取说明：${run.current_status_message || '未记录'}。`
}

onMounted(async () => {
  await load()
  timer = setInterval(load, 3000)
})
onUnmounted(() => clearInterval(timer))
</script>

<style scoped>
.shadow-page { display: flex; flex-direction: column; gap: 12px; }
.header { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.toolbar { display: flex; gap: 8px; align-items: center; margin-top: 12px; }
.run-card { margin-top: 12px; }
.images { display: grid; grid-template-columns: repeat(auto-fill, minmax(112px, 1fr)); gap: 10px; margin-top: 12px; }
.group-title { margin-top: 12px; font-size: 13px; font-weight: 600; color: #303133; }
.images img, .empty { width: 100%; aspect-ratio: 1; object-fit: cover; border-radius: 6px; background: #f5f7fa; }
.images figure { cursor: zoom-in; }
.empty.wide { display: grid; place-items: center; min-height: 96px; color: #909399; font-size: 12px; border: 1px dashed #dcdfe6; }
.empty { display: grid; place-items: center; color: #c0c4cc; }
figcaption { margin-top: 4px; font-size: 12px; color: #606266; text-align: center; }
.score { color: #409eff; font-weight: 600; }
.error { margin-top: 8px; color: #f56c6c; font-size: 12px; }
.hint { margin-top: 8px; color: #909399; font-size: 12px; }
@media (max-width: 768px) { .toolbar { align-items: stretch; } .toolbar .el-input-number { flex: 1; } }
</style>
