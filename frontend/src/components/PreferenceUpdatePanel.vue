<template>
  <el-card class="preference-update-panel" shadow="never">
    <template #header><span class="card-heading"><AppIcon name="train" />偏好更新</span></template>
    <p>平时在「日常偏好」留下反馈；检查更新会自动训练并比较，不会自动替换当前结果。</p>
    <div class="update-actions">
      <el-tag :type="activeVersion ? 'success' : 'info'">{{ activeVersion ? `当前：${activeVersion}` : '当前使用基础分' }}</el-tag>
      <el-button type="primary" :loading="submitting" :disabled="!canCheck" @click="checkUpdate">
        {{ pendingRequest ? '重试原更新请求' : '检查更新' }}
      </el-button>
      <el-button v-if="latest?.status === 'ready' || pendingApply" type="success" :loading="applying"
                 :disabled="!pendingApply && (busy || !!connectionError)" @click="applyUpdate">
        {{ pendingApply ? '确认原应用请求' : '应用此更新' }}
      </el-button>
      <el-button v-if="latest?.job?.status === 'paused'" :loading="controlling" @click="control('resume')">恢复检查</el-button>
      <el-button v-if="['queued', 'running', 'paused'].includes(latest?.job?.status)" :disabled="controlling"
                 @click="control('cancel')">取消检查</el-button>
    </div>
    <el-alert v-if="connectionError" type="warning" :closable="false" :title="connectionError" />
    <el-alert v-if="actionError" type="error" :closable="false" :title="actionError" />
    <el-alert v-if="pendingRequest" type="warning" :closable="false"
              title="原更新请求尚未确认。重试只查询或继续同一次请求，不会另建候选。" />
    <el-alert v-if="pendingApply" type="warning" :closable="false"
              title="原应用请求尚未确认。请确认原请求，不要另发更新。" />
    <div v-if="latest" class="update-result" aria-live="polite">
      <h3>{{ statusText }}</h3>
      <p>{{ explanation }}</p>
      <el-progress v-if="busy && latest.job?.status !== 'paused'" :percentage="0" indeterminate :duration="2" :show-text="false" />
      <p v-if="latest.report?.training_counts" class="feedback-counts">
        本次学习：比较 {{ latest.report.training_counts.pairs || 0 }} 条 · 喜恶 {{ latest.report.training_counts.thumbs || 0 }} 条 · 数字分 {{ latest.report.training_counts.scores || 0 }} 条
      </p>
      <p v-if="latest.report?.structure">可用新鲜比较 {{ latest.report.structure.overall?.pairs || 0 }} 对；独立性和分层也须满足检验要求。</p>
      <p v-if="latest.activation_job">应用任务：{{ latest.activation_job.detail || jobText(latest.activation_job.status) }}</p>
      <details>
        <summary>查看更新依据</summary>
        <pre>{{ JSON.stringify(latest.report, null, 2) }}</pre>
      </details>
    </div>
    <p v-else-if="initialized && !connectionError">尚未检查更新。证据不足或没有可信改善时，继续保留当前结果。</p>
    <p v-else>正在恢复服务器状态…</p>
  </el-card>
</template>

<script setup>
import { computed, onActivated, onDeactivated, onMounted, onUnmounted, ref } from 'vue'
import { api, errText } from '../api'

const emit = defineEmits(['changed'])
const requestKey = 'sophos-preference-update-request-v1'
const applyKey = 'sophos-preference-update-apply-v1'
const latest = ref(null)
const activeVersion = ref(null)
const pendingRequest = ref('')
const pendingApply = ref('')
const initialized = ref(false)
const submitting = ref(false)
const applying = ref(false)
const controlling = ref(false)
const connectionError = ref('')
const actionError = ref('')
let abort = new AbortController()
let disposed = false
let active = false
let pollEpoch = 0
let timer = null
let loading = false
let lastResult = ''

const busy = computed(() => ['queued', 'running', 'paused'].includes(latest.value?.job?.status)
  || ['queued', 'running', 'paused'].includes(latest.value?.activation_job?.status))
const canCheck = computed(() => !submitting.value && !pendingApply.value && (!!pendingRequest.value
  || (initialized.value && !busy.value && !connectionError.value)))
const statusText = computed(() => ({ queued: '更新已排队', training: '正在学习反馈', evaluating: '正在检验候选',
  ready: '候选通过发布检验', keep_current: '保留当前结果', failed: '本次检查未完成',
  paused: '检查已暂停', cancelled: '检查已取消', published: '更新已应用' })[latest.value?.status] || '检查更新中')
const explanation = computed(() => {
  const update = latest.value
  if (update?.status === 'ready') return '同时与基础分和当前模型比较通过。应用前还会核对反馈、输入和当前发布是否变化。'
  if (update?.status === 'published') return '已完成原子发布；原始面容识别、基础分和用户反馈保持不变。'
  if (update?.status === 'failed') return update.error || '检查失败，没有替换当前结果。'
  if (update?.status === 'paused') return '候选和已固定的测试继续保留，恢复不会换一批测试碰运气。'
  if (update?.status === 'cancelled') return '没有替换当前结果；已经使用的测试组不会重复当作新鲜证据。'
  const reasons = update?.report?.reasons || []
  if (reasons.includes('insufficient_training_feedback')) return '可用于学习的反馈还不够，继续日常反馈即可。'
  if (reasons.includes('candidate_already_tested')) return '同一候选已检验过，不再换新测试重复尝试。'
  if (reasons.some(reason => reason.startsWith('insufficient_'))) return '新鲜比较数量或独立性不足，尚不能证明更新更好；没有消耗这些测试。'
  if (reasons.some(reason => reason.includes('missing_'))) return '部分测试输入不完整，不能靠跳过缺失对象提高成绩；当前结果不变。'
  if (update?.status === 'keep_current') return '没有同时证明优于基础分和当前模型，或分层表现不满足要求；当前结果不变。'
  return '自动选择训练侧参数、固定候选，再检查新鲜证据。无需管理特征或评估 Run。'
})

function jobText(status) {
  return ({ queued: '排队中', running: '进行中', done: '已完成', failed: '失败，当前结果未替换', paused: '已暂停', cancelled: '已取消' })[status] || status
}

function errorText(error) {
  return typeof error?.response?.data?.detail === 'string' ? error.response.data.detail : errText(error)
}

function save(key, value) {
  if (value) sessionStorage.setItem(key, value)
  else sessionStorage.removeItem(key)
}

async function load() {
  if (loading || disposed || !active) return
  loading = true
  try {
    const { data } = await api.get('/preference/updates', { signal: abort.signal })
    if (disposed || !active) return
    latest.value = data.latest
    activeVersion.value = data.active_version
    connectionError.value = ''
    initialized.value = true
    const result = `${data.latest?.id}:${data.latest?.status}:${data.active_version}`
    if (result !== lastResult) { lastResult = result; emit('changed') }
    if (pendingApply.value && String(data.latest?.id) === pendingApply.value && data.latest.activation_job) {
      save(applyKey, '')
      pendingApply.value = ''
    }
  } catch (error) {
    if (!disposed && active) connectionError.value = '无法确认服务器状态；不会因此另发训练或应用请求。'
  } finally {
    loading = false
  }
}

async function poll(epoch) {
  await load()
  if (!disposed && active && epoch === pollEpoch) timer = setTimeout(() => poll(epoch), 2000)
}

async function checkUpdate() {
  if (!canCheck.value) return
  submitting.value = true
  actionError.value = ''
  try {
    const requestId = pendingRequest.value || globalThis.crypto?.randomUUID?.()
      || `update-${Date.now()}-${Math.random().toString(36).slice(2)}`
    save(requestKey, requestId)
    pendingRequest.value = requestId
    const { data } = await api.post('/preference/updates', { request_id: requestId }, { signal: abort.signal })
    if (disposed) return
    latest.value = data
    save(requestKey, '')
    pendingRequest.value = ''
    await load()
  } catch (error) {
    if (!disposed) {
      actionError.value = errorText(error)
      if (error?.response?.status === 409) { save(requestKey, ''); pendingRequest.value = ''; await load() }
    }
  } finally { submitting.value = false }
}

async function applyUpdate() {
  if (applying.value) return
  applying.value = true
  actionError.value = ''
  try {
    const updateId = pendingApply.value || String(latest.value.id)
    save(applyKey, updateId)
    pendingApply.value = updateId
    await api.post(`/preference/updates/${updateId}/apply`, {}, { signal: abort.signal })
    if (disposed) return
    save(applyKey, '')
    pendingApply.value = ''
    await load()
  } catch (error) {
    if (!disposed) {
      actionError.value = errorText(error)
      if ([400, 404, 409].includes(error?.response?.status)) { save(applyKey, ''); pendingApply.value = '' }
    }
  } finally { applying.value = false }
}

async function control(action) {
  controlling.value = true
  try {
    await api.post(`/jobs/${latest.value.job.id}/${action}`, {}, { signal: abort.signal })
    await load()
  } catch (error) { if (!disposed) actionError.value = errorText(error) }
  finally { controlling.value = false }
}

function startPolling() {
  if (active || disposed) return
  active = true
  if (abort.signal.aborted) abort = new AbortController()
  pollEpoch += 1
  poll(pollEpoch)
}

function stopPolling() {
  active = false
  pollEpoch += 1
  if (timer) { clearTimeout(timer); timer = null }
  abort.abort()
}

onMounted(() => {
  try {
    pendingRequest.value = sessionStorage.getItem(requestKey) || ''
    pendingApply.value = sessionStorage.getItem(applyKey) || ''
  } catch { actionError.value = '无法读取重试记录；提交前必须能保存请求标识。' }
  startPolling()
})
onActivated(startPolling)
onDeactivated(stopPolling)
onUnmounted(() => {
  disposed = true
  stopPolling()
})
</script>

<style scoped>
.preference-update-panel { margin-bottom: 16px; }
.preference-update-panel p { line-height: 1.7; color: var(--el-text-color-regular); overflow-wrap: anywhere; }
.update-actions { display: flex; align-items: center; flex-wrap: wrap; gap: 12px; }
.update-actions .el-button { margin-left: 0; }
.el-alert { margin-top: 12px; }
.update-result { margin-top: 16px; }
.update-result h3 { font-size: 16px; }
summary { cursor: pointer; padding: 12px 0; }
pre { max-height: 360px; overflow: auto; white-space: pre-wrap; overflow-wrap: anywhere; font-size: 12px; }
</style>
