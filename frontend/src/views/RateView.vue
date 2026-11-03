<template>
  <el-skeleton v-if="loading" class="surface loading-surface" :rows="8" animated aria-label="正在加载面容" />
  <div v-else-if="!face" class="surface empty-surface">
    <el-result icon="success" title="没有待评分的面容">
      <template #extra><el-button @click="load"><AppIcon name="refresh" />刷新</el-button></template>
    </el-result>
  </div>
  <div v-else class="rating-workspace">
    <el-card shadow="never" class="rating-card">
      <div class="queue-strip"><span class="queue-label"><span class="status-dot"></span>评分队列</span>
        <div><span>待评总数 <strong>{{ total }}</strong></span><span>本批剩余 <strong>{{ queue.length - 1 }}</strong></span></div>
      </div>
      <div class="rating-overview">
        <div class="rating-portrait"><img :src="face.rep_thumb" class="rate-face-img" alt="当前待评分面容" /><span class="portrait-badge">#{{ face.id }}</span></div>
        <div class="rating-info">
          <h2>面容信息 <span>#{{ face.id }}</span></h2>
          <div class="face-stat-grid">
            <div class="face-stat"><span>基础分</span><strong>{{ face.base_score ?? '—' }}</strong></div>
            <div v-if="face.personalized_score != null" class="face-stat"><span>个性化分</span><strong>{{ face.personalized_score }}</strong></div>
            <div class="face-stat"><span>样本帧数</span><strong>{{ face.n_samples }}<small> 帧</small></strong></div>
            <div v-if="face.female_prob_mean != null" class="face-stat"><span>女性概率</span><strong>{{ Math.round(face.female_prob_mean * 100) }}<small>%</small></strong></div>
            <div v-if="face.clip_female_mean != null" class="face-stat"><span>CLIP 女性概率</span><strong>{{ Math.round(face.clip_female_mean * 100) }}<small>%</small></strong></div>
          </div>
          <div class="source-label">来源视频</div>
          <button class="source-video" @click="playCurrent"><AppIcon name="play" /><span>{{ face.video_filename }}</span><span class="source-time"><AppIcon name="clock" />{{ fmtTime(face.timestamp_sec) }}</span></button>
          <div class="rating-flags">
            <el-tag v-if="face.my_rating" type="success" effect="plain">已评：{{ face.my_rating }}</el-tag>
            <span>遮挡标记</span><el-switch :disabled="locked" v-model="face.occluded" active-text="有遮挡" inactive-text="无" @change="toggleOcclusion" />
          </div>
        </div>
      </div>
      <div class="rating-controls">
        <div class="section-heading"><h3>评分</h3></div>
        <div class="rating-scale"><el-button v-for="n in 10" :key="n" :disabled="locked" @click="rate('score', n)">{{ n }}</el-button></div>
        <div class="rating-verdicts">
          <el-button type="success" size="large" :disabled="locked" @click="rate('thumbs', 'up')"><AppIcon name="up" />好评</el-button>
          <el-button type="danger" size="large" :disabled="locked" @click="rate('thumbs', 'down')"><AppIcon name="down" />差评</el-button>
        </div>
      </div>
    </el-card>
    <div class="rating-utilities">
      <el-button :disabled="locked" @click="skip"><AppIcon name="skip" />跳过这张</el-button>
      <el-button :loading="undoing" :disabled="locked" @click="undoLast"><AppIcon name="undo" />撤销上一条</el-button>
      <el-button type="primary" plain :disabled="locked" @click="openCurrentVideoFaces"><AppIcon name="grid" />本片面容</el-button>
    </div>
    <PlayerDialog ref="playerRef" />
    <FaceRatingDrawer ref="faceDrawerRef" :video="currentVideo" @rated="onVideoFacesRated" />
  </div>
</template>

<script setup>
import { computed, onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { api, errText } from '../api'
import { ui } from '../ui'
import PlayerDialog from '../components/PlayerDialog.vue'
import FaceRatingDrawer from '../components/FaceRatingDrawer.vue'

const queue = ref([])
const total = ref(0)
const loading = ref(true)
const submitting = ref(false)
const occluding = ref(false)
const locked = computed(() => submitting.value || undoing.value || occluding.value || loading.value)
const face = computed(() => queue.value[0] || null)
const playerRef = ref(null)
const faceDrawerRef = ref(null)
const currentVideo = ref(null)

function fmtTime(sec) {
  if (sec == null) return '—'
  const m = Math.floor(sec / 60), s = Math.floor(sec % 60)
  return `${m}:${String(s).padStart(2, '0')}`
}

// R5.2：预取接下来几张缩略图——评分点击后下一张立即可见，
// 不再等网络盘上的 JPEG 下载（配合缩略图端点的 immutable 缓存头）
function prefetchNext() {
  queue.value.slice(1, 4).forEach(f => { const im = new Image(); im.src = f.rep_thumb })
}

async function load() {
  loading.value = true
  try {
    // order=random：未评面容随机抽样（R5.2），避免按 id 顺序总在刷同几个视频
    const r = await api.get('/faces', { params: { unrated: true, page_size: 100, order: 'random' } })
    queue.value = r.data.items
    total.value = r.data.total
    prefetchNext()
  } catch (e) {
    ElMessage.error(errText(e))
  } finally {
    loading.value = false
  }
}

function playCurrent() {
  if (!face.value || !face.value.stream_url) {
    ElMessage.warning('该面容暂无可用视频流')
    return
  }
  playerRef.value?.open({
    title: face.value.video_filename,
    stream_url: face.value.stream_url,
    hls_url: face.value.hls_url,       // R8：移动端 HLS 会话
    stream_mode: face.value.stream_mode,
    duration: face.value.duration_sec,  // R10：真实总时长（进度条钉死不随缓冲增长）
    startAt: face.value.timestamp_sec,  // 跳到面容出现的时刻
  })
}

function openCurrentVideoFaces() {
  if (!face.value) return
  currentVideo.value = { id: face.value.video_id, filename: face.value.video_filename,
                         identity_count: null }
  faceDrawerRef.value?.open()
}

function onVideoFacesRated() {
  const rated = queue.value.find(item => item.video_id === currentVideo.value?.id)
  if (rated) rated.my_rating = rated.my_rating || 'up'
}

async function rate(type, value) {
  if (locked.value || !face.value) return
  submitting.value = true
  const submittedId = face.value.id
  try {
    await api.post(`/faces/${submittedId}/rating`, { type, value })
    queue.value = queue.value.filter(item => item.id !== submittedId)
    total.value = Math.max(0, total.value - 1)
    prefetchNext()
    if (!queue.value.length) await load()
  } catch (e) {
    ElMessage.error(errText(e))
  } finally {
    submitting.value = false
  }
}

// R1(P2)：遮挡人工标记（manual 覆盖 auto）。遮挡面容保留可评分，仅影响训练隔离
async function toggleOcclusion(val) {
  if (locked.value || !face.value) return
  const target = face.value
  occluding.value = true
  try {
    await api.post(`/faces/${target.id}/occlusion`, { occluded: !!val })
  } catch (e) {
    target.occluded = !val  // 回滚 UI
    ElMessage.error(errText(e))
  } finally {
    occluding.value = false
  }
}

function skip() {
  if (locked.value || !face.value) return
  queue.value.push(queue.value.shift())  // 挪到队尾
  prefetchNext()
}

// R12：撤销最近一次评分/对比（跨页全局最近一条）。撤销的是评分时把该面容
// 放回队首直接重评；撤销的是对比时仅提示（对比页会重新摆出那一对）。
const undoing = ref(false)

async function undoLast() {
  if (locked.value) return
  undoing.value = true
  try {
    const r = await api.post('/faces/undo')
    if (r.data.kind === 'rating') {
      const fr = await api.get(`/faces/${r.data.identity_id}`)
      queue.value = queue.value.filter(item => item.id !== fr.data.id)
      queue.value.unshift(fr.data)  // 放到队首：下一屏即这张，可重新打分
      total.value += 1
      prefetchNext()
      ElMessage.success('已撤销上一条评分，这张面容已回到队首')
    } else if (r.data.kind === 'exposure') {
      ElMessage.success('已撤销整次日常反馈（同时喜欢 / 不喜欢也一并撤销）')
    } else {
      ElMessage.success('已撤销最近一次对比（对比页可重新选择）')
    }
  } catch (e) {
    if (e?.response?.status === 404) ElMessage.info('没有可撤销的记录')
    else ElMessage.error(errText(e))
  } finally {
    undoing.value = false
  }
}

onMounted(load)
</script>
