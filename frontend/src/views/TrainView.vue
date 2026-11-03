<template>
  <div class="train-workspace">
    <PreferenceUpdatePanel @changed="load" />
    <details class="advanced-training">
      <summary>高级：研究评估、模型文件与发布回退</summary>
      <el-alert type="info" :closable="false" title="以下旧训练与历史评估仅供研究，不能凭合法 E0 启用候选。日常更新请使用上方入口。" style="margin-bottom:16px" />
    <el-card class="training-panel" shadow="never" style="margin-bottom:16px">
      <template #header><span class="card-heading"><AppIcon name="train" />旧线性训练（研究）</span></template>
      <div style="display:flex; gap:14px; align-items:center; flex-wrap:wrap">
        <el-button type="primary" :loading="training" @click="startTrain">
          <AppIcon name="play" />运行旧训练对照
        </el-button>
        <el-tag v-if="status.active_version" type="success" effect="dark">
          已启用：{{ status.active_version }}
        </el-tag>
        <el-tag v-else type="info" effect="plain">使用基础分</el-tag>
        <el-tag type="warning" effect="plain">研究产物不自动启用</el-tag>
        <el-button v-if="status.active_version" size="small" :disabled="activating"
                   @click="deactivate">停用</el-button>
      </div>
      <el-alert v-if="lastJob && lastJob.status === 'failed'" type="error" :closable="false"
                style="margin-top:10px" :title="'上次训练失败：' + (lastJob.error || '').slice(0, 160)" />
      <!-- R14：启用/停用为后台任务（interactive 池），大库上分钟级——进度横幅 -->
      <div v-if="activating" style="margin-top:10px">
        <el-progress :percentage="activatePct"
                     :indeterminate="!activateProgress.total" :duration="2" />
        <div style="margin-top:4px; color:#909399; font-size:12px">
          {{ activateProgress.detail || '排队中…' }}
          <template v-if="activateProgress.total">
            （{{ activateProgress.done }} / {{ activateProgress.total }}）
          </template>
        </div>
      </div>
    </el-card>
    <el-card shadow="never" style="margin-top:16px">
      <template #header>已发布快照回退</template>
      <div class="restore-actions">
        <el-select v-model="restoreRunId" placeholder="选择此前已发布的快照" style="max-width:100%; width:320px">
          <el-option v-for="run in publishedRuns.filter(item => item.restorable)" :key="run.id" :value="run.id"
                     :label="`${run.model_version} · #${run.id} · ${run.activated_at}`" />
        </el-select>
        <el-button :disabled="!restoreRunId || activating" @click="restorePublished">回退此快照</el-button>
      </div>
    </el-card>

    <el-card shadow="never" style="margin-bottom:16px">
      <template #header>
        <div style="display:flex; justify-content:space-between; align-items:center">
          <span class="card-heading"><AppIcon name="pair" />独立评估</span>
          <div style="display:flex; gap:8px">
            <el-select v-model="evaluationModelVersion" size="small" style="width:120px">
              <el-option v-for="version in versions" :key="version.version"
                         :value="version.version" :label="version.version" />
            </el-select>
            <el-button size="small" :loading="cachingFeatures" @click="startFeatureCache">
              构建SCUT特征
            </el-button>
            <el-button size="small" :loading="evaluating" @click="createEvaluation">
              生成评估
            </el-button>
          </div>
        </div>
      </template>
      <el-empty v-if="!evaluationRuns.length" description="暂无评估"
                :image-size="60" />
      <div v-else class="mobile-scroll">
        <el-table :data="evaluationRuns" size="small">
          <el-table-column prop="id" label="Run" width="70" />
          <el-table-column prop="model_version" label="模型" width="80" />
          <el-table-column prop="pair_cutoff_id" label="Pair截止" width="90" />
          <el-table-column prop="created_at" label="时间" width="170" />
          <el-table-column label="E0 被评估514维" min-width="150">
            <template #default="{ row }">{{ resultText(row, 'E0') }}</template>
          </el-table-column>
          <el-table-column label="E1 仅基础分" min-width="150">
            <template #default="{ row }">{{ resultText(row, 'E1') }}</template>
          </el-table-column>
          <el-table-column label="E2–E4" min-width="150">
            <template #default="{ row }">{{ blockedText(row) }}</template>
          </el-table-column>
          <el-table-column label="训练隔离" width="100">
            <template #default="{ row }">{{ trainingPairsText(row) }}</template>
          </el-table-column>
          <el-table-column type="expand">
            <template #default="{ row }">
              <div class="evaluation-detail">
                <div v-for="item in stratifiedCounts(row)" :key="item.name" class="stratum-row">
                  <span>{{ item.name }}</span><span>{{ item.count }} 对</span>
                </div>
              </div>
            </template>
          </el-table-column>
        </el-table>
      </div>
    </el-card>

    <el-card shadow="never">
      <template #header>
        <div style="display:flex; justify-content:space-between; align-items:center">
          <span class="card-heading"><AppIcon name="train" />模型版本</span>
          <div style="display:flex; gap:8px; align-items:center">
            <el-upload :show-file-list="false" :http-request="doImport" accept=".zip"
                       :disabled="importing">
              <el-button size="small" :loading="importing">导入</el-button>
            </el-upload>
            <el-button size="small" @click="load">刷新</el-button>
          </div>
        </div>
      </template>
      <el-empty v-if="!versions.length" description="暂无模型" :image-size="60" />
      <div v-else class="mobile-scroll">
        <el-table :data="versions" size="small">
          <el-table-column prop="version" label="版本" width="80" />
          <el-table-column prop="n_abs" label="绝对评分数" width="110" />
          <el-table-column prop="n_pair" label="对比数" width="90" />
          <el-table-column prop="mae_train" label="MAE(训练)" width="110" />
          <el-table-column prop="r2_train" label="R²(训练)" width="100" />
          <el-table-column prop="pair_acc" label="对比准确率" width="110" />
          <el-table-column prop="created_at" label="训练时间" width="170" />
          <el-table-column label="激活评估" width="220">
            <template #default="{ row }">
              <el-select v-model="evaluationSelections[row.version]"
                         size="small" clearable placeholder="选择评估 run"
                         :disabled="row.active">
                <el-option v-for="run in evaluationRuns.filter(item => item.model_version === row.version && canActivate(item))"
                           :key="run.id"
                           :value="run.id" :label="evaluationOption(run)" />
              </el-select>
            </template>
          </el-table-column>
          <el-table-column label="操作" width="200">
            <template #default="{ row }">
              <el-button v-if="row.active" size="small" type="success" plain disabled>已启用</el-button>
              <el-button v-else size="small" type="primary" :disabled="activating || !evaluationSelections[row.version]"
                         @click="activate(row.version)">启用</el-button>
              <el-button size="small" @click="exportVersion(row.version)">导出</el-button>
            </template>
          </el-table-column>
        </el-table>
      </div>
    </el-card>
    </details>
  </div>
</template>

<script setup>
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { api, errText } from '../api'
import PreferenceUpdatePanel from '../components/PreferenceUpdatePanel.vue'

const status = ref({ active_version: null, last_job: null })
const lastJob = computed(() => status.value.last_job)
const versions = ref([])
const publishedRuns = ref([])
const restoreRunId = ref(null)
const evaluationRuns = ref([])
const evaluationSelections = ref({})
const evaluationModelVersion = ref('')
const training = ref(false)
const importing = ref(false)
const evaluating = ref(false)
const cachingFeatures = ref(false)
const featureJob = ref(null)
// R14：启用/停用为 interactive 池后台任务——点击后立即得到响应，进度在此展示
const activating = ref(false)
const activateProgress = ref({ done: 0, total: 0, detail: '' })
let activateTimer = null

const activatePct = computed(() => (activateProgress.value.total
  ? Math.round(100 * activateProgress.value.done / activateProgress.value.total)
  : 0))

async function load() {
  try {
    status.value = (await api.get('/train/status')).data
    versions.value = (await api.get('/train/versions')).data.versions
    publishedRuns.value = (await api.get('/train/score-runs')).data.items
    evaluationRuns.value = (await api.get('/preference-evaluations/runs')).data.items
    evaluationModelVersion.value = versions.value[0]?.version || ''
  } catch (e) {
    ElMessage.error(errText(e))
  }
}

async function createEvaluation() {
  if (!evaluationModelVersion.value) {
    ElMessage.warning('没有可评估的模型版本')
    return
  }
  evaluating.value = true
  try {
    const r = await api.post('/preference-evaluations/runs', {
      model_version: evaluationModelVersion.value,
    })
    evaluationRuns.value = [r.data, ...evaluationRuns.value]
    ElMessage.success(`独立评估 #${r.data.id} 已生成`)
  } catch (e) {
    ElMessage.error(errText(e))
  } finally {
    evaluating.value = false
  }
}

async function startFeatureCache() {
  cachingFeatures.value = true
  try {
    const r = await api.post('/preference-evaluations/feature-caches')
    if (!r.data.job) {
      if (r.data.status === 'partial') {
        ElMessage.warning(`已有 ${r.data.cached_identities}/${r.data.expected_identities} 个评分观察可用，其余缺少原始评分图像`)
      } else {
        ElMessage.success('SCUT 特征缓存已就绪')
      }
      return
    }
    featureJob.value = r.data.job
    ElMessage.success(`SCUT 特征任务 #${r.data.job.id} 已提交`)
    for (let i = 0; i < 600; i++) {
      await new Promise(resolve => setTimeout(resolve, 1000))
      const job = (await api.get(`/jobs/${r.data.job.id}`)).data
      featureJob.value = job
      if (job.status === 'done') {
        if (job.result?.status === 'partial') {
          ElMessage.warning(`已缓存 ${job.result.identities}/${job.result.expected_identities} 个评分观察，其余缺少原始评分图像`)
        } else {
          ElMessage.success('SCUT 特征缓存完成，E3/E4 可评估')
        }
        break
      }
      if (job.status === 'failed') {
        ElMessage.error((job.error || '').slice(0, 180))
        break
      }
    }
  } catch (e) {
    ElMessage.error(errText(e))
  } finally {
    cachingFeatures.value = false
  }
}

function resultText(run, experiment) {
  const row = run.results.find(item => item.experiment === experiment)
  if (!row) return '—'
  if (row.status !== 'ready') return row.detail?.reason || '暂无有效样本'
  return `${row.correct_count}/${row.pair_count} · ${(row.accuracy * 100).toFixed(1)}%` +
    (Number.isFinite(row.ci_low) && Number.isFinite(row.ci_high)
      ? `（95% CI ${(row.ci_low * 100).toFixed(1)}–${(row.ci_high * 100).toFixed(1)}%）` : '（关联区间见更新依据）')
}

function blockedText(run) {
  const blocked = run.results.filter(item => ['E2', 'E3', 'E4'].includes(item.experiment) && item.status === 'blocked')
  return blocked.length ? blocked.map(item => `${item.experiment}: ${item.detail?.reason || '未就绪'}`).join('；') : '已就绪'
}

function trainingPairsText(run) {
  const item = run.results.find(row => row.experiment === 'E2')
  return item?.detail?.training_pairs ?? '—'
}

function canActivate(run) {
  return run.status === 'ready' && run.evaluation_version === 'preference-release-v1'
    && run.manifest?.gate?.decision === 'ready'
}

function evaluationOption(run) {
  const e0 = run.results.find(item => item.experiment === 'E0')
  const accuracy = e0?.status === 'ready' && e0.pair_count
    ? ` · E0 ${(e0.accuracy * 100).toFixed(1)}%` : ''
  return `#${run.id} ${run.model_version}${accuracy}`
}

function stratifiedCounts(run) {
  const counts = run.manifest?.stratified_pair_counts || {}
  return Object.entries(counts)
    .map(([name, count]) => ({ name, count }))
    .sort((a, b) => b.count - a.count || a.name.localeCompare(b.name))
}

// 页面刷新后恢复进行中的启用/停用任务
async function restoreActivateJob() {
  try {
    const r = await api.get('/jobs', { params: { active: true, limit: 20 } })
    const job = r.data.items.find(item =>
      (item.type === 'activate' || item.type === 'deactivate')
      && (item.status === 'queued' || item.status === 'running'))
    if (job) watchActivateJob(job.id)
  } catch { /* 忽略 */ }
}

function watchActivateJob(jobId) {
  activating.value = true
  activateProgress.value = { done: 0, total: 0, detail: '' }
  if (activateTimer) clearInterval(activateTimer)
  activateTimer = setInterval(async () => {
    try {
      const b = (await api.get(`/jobs/${jobId}`)).data
      activateProgress.value = {
        done: b.done, total: b.total, detail: b.detail || '',
      }
      if (b.status === 'done') {
        stopWatchActivate()
        const res = b.result || {}
        ElMessage.success(res.videos_recomputed != null
          ? `完成，已重算 ${res.videos_recomputed} 个视频的综合分`
          : '完成')
        await load()
      } else if (b.status === 'failed') {
        stopWatchActivate()
        ElMessage.error(('启用/停用失败：' + (b.error || '')).slice(0, 160))
      } else if (b.status === 'cancelled' || b.status === 'paused') {
        stopWatchActivate()
      }
    } catch { /* 下个周期重试 */ }
  }, 1000)
}

function stopWatchActivate() {
  if (activateTimer) { clearInterval(activateTimer); activateTimer = null }
  activating.value = false
}

async function startTrain() {
  training.value = true
  try {
    const r = await api.post('/train/start')
    ElMessage.success(`训练任务 #${r.data.job.id} 已提交`)
    // 轮询直至结束
    for (let i = 0; i < 100; i++) {
      await new Promise(res => setTimeout(res, 500))
      const body = (await api.get(`/jobs/${r.data.job.id}`)).data
      if (body.status === 'done') {
        await load()
        // R14.2：训练产物必须可见——job 结果里有版本号而列表缺失 = 环境/挂载问题，明示而非静默
        const v = body.result?.version
        if (v && !versions.value.some(x => x.version === v)) {
          ElMessage.warning(`已训练 ${v}，但未出现在版本列表——请检查 data/models 卷挂载与容器日志`)
        } else {
          ElMessage.success(`研究训练完成（${v || '新版本'}），不构成发布许可`)
        }
        break
      }
      if (body.status === 'failed') { ElMessage.error((body.error || '').slice(0, 160)); break }
    }
    await load()
  } catch (e) {
    ElMessage.error(errText(e))
  } finally {
    training.value = false
  }
}

// R14：启用/停用走后台任务（interactive 池）——点击立刻得到响应（202 + job），
// 全库个性化分应用与聚合重算的进度在上方横幅展示。
async function activate(version) {
  if (activating.value) return
  const evaluationRunId = evaluationSelections.value[version]
  const selectedRun = evaluationRuns.value.find(run =>
    run.id === evaluationRunId && run.model_version === version && canActivate(run))
  if (!selectedRun) {
    ElMessage.warning('请先生成并选择该版本的独立评估 run')
    return
  }
  try {
    const r = await api.post(`/train/activate/${version}`, { evaluation_run_id: evaluationRunId })
    ElMessage.success('启用任务已提交，正在应用个性化分…')
    watchActivateJob(r.data.job.id)
  } catch (e) {
    ElMessage.error(errText(e))
  }
}

async function deactivate() {
  if (activating.value) return
  try {
    const r = await api.post('/train/deactivate')
    ElMessage.success('停用任务已提交，正在回退基础分…')
    watchActivateJob(r.data.job.id)
  } catch (e) {
    ElMessage.error(errText(e))
  }
}

async function restorePublished() {
  if (!restoreRunId.value || activating.value) return
  try {
    const response = await api.post(`/train/restore-score-run/${restoreRunId.value}`)
    watchActivateJob(response.data.job.id)
  } catch (error) { ElMessage.error(errText(error)) }
}

// R11：偏好模型导出/导入。导出 = 单个 zip（模型参数 + 训练指标，几 KB），
// 导入 = 落盘为新版本（冲突自动重编号），不自动启用。
async function exportVersion(version) {
  try {
    const r = await api.get(`/train/versions/${version}/export`, { responseType: 'blob' })
    const url = URL.createObjectURL(r.data)
    const a = document.createElement('a')
    a.href = url
    a.download = `sophos-personalizer-${version}.zip`
    a.click()
    URL.revokeObjectURL(url)
  } catch (e) {
    ElMessage.error(errText(e))
  }
}

async function doImport({ file }) {
  importing.value = true
  const fd = new FormData()
  fd.append('file', file)
  try {
    const r = await api.post('/train/import', fd, {
      headers: { 'Content-Type': 'multipart/form-data' },
    })
    ElMessage.success(`已导入为 ${r.data.meta.version}，尚未通过发布检验，不自动启用`)
    await load()
  } catch (e) {
    ElMessage.error(errText(e))
  } finally {
    importing.value = false
  }
}

onMounted(async () => {
  await Promise.all([load(), restoreActivateJob()])
})
onUnmounted(stopWatchActivate)
</script>

<style scoped>
.advanced-training > summary { cursor: pointer; padding: 16px 0; }
.restore-actions { display: flex; gap: 12px; flex-wrap: wrap; }
.evaluation-detail { max-width: 480px; display: flex; flex-direction: column; gap: 4px; }
.stratum-row { display: flex; justify-content: space-between; gap: 16px; color: #606266; font-size: 13px; }
</style>
