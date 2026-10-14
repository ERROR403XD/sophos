<template>
  <div class="pair-workspace">
    <div class="surface pair-toolbar">
      <div class="toolbar-field"><span class="field-label">对比策略</span>
        <el-radio-group v-model="strategy" :disabled="locked" :size="ui.isMobile ? 'small' : 'default'" @change="load">
          <el-radio-button value="isolated_training">训练池优先</el-radio-button>
          <el-radio-button value="diverse">人物优先</el-radio-button>
          <el-radio-button value="similar">相似分数</el-radio-button>
          <el-radio-button value="random">随机</el-radio-button>
        </el-radio-group>
      </div>
      <div class="toolbar-actions">
        <el-button :disabled="locked" @click="load"><AppIcon name="refresh" />换一对</el-button>
        <el-button :loading="undoing" :disabled="locked" @click="undoLast"><AppIcon name="undo" />撤销上一条</el-button>
        <el-button type="primary" plain :disabled="!pair || locked" @click="openVideoFaces('a')">A 侧面容</el-button>
        <el-button type="primary" plain :disabled="!pair || locked" @click="openVideoFaces('b')">B 侧面容</el-button>
      </div>
    </div>
    <el-skeleton v-if="loading" class="surface loading-surface" :rows="8" animated />
    <el-empty v-else-if="!pair" class="surface empty-surface" description="暂无可对比的面容" />
    <div v-else class="pair-grid" :class="{ mobile: ui.isMobile }">
      <el-card v-for="side in ['a', 'b']" :key="side" shadow="hover" class="pair-card" :aria-disabled="locked" tabindex="0" role="button"
               :aria-label="'选择 ' + side.toUpperCase() + ' 更好'" @click="choose(side)" @keydown.enter.self="choose(side)" @keydown.space.prevent.self="choose(side)">
        <div class="pair-portrait"><img :src="pair[side].rep_thumb" class="pair-face-img" :alt="side.toUpperCase() + ' 侧面容'" /><span class="pair-letter">{{ side.toUpperCase() }}</span></div>
        <div class="pair-card-info">
          <div class="pair-filename" :title="pair[side].video_filename">{{ pair[side].video_filename }}</div>
          <div class="pair-metadata">
            <div><span>基础分</span><strong>{{ pair[side].base_score ?? '—' }}</strong></div>
            <div v-if="pair[side].female_prob_mean != null"><span>女性概率</span><strong>{{ Math.round(pair[side].female_prob_mean * 100) }}<small>%</small></strong></div>
            <el-button type="primary" plain @click.stop="playSide(side)"><AppIcon name="play" />播放</el-button>
          </div>
        </div>
      </el-card>
      <span class="versus-badge" aria-hidden="true">VS</span>
    </div>
    <div v-if="pair" class="pair-verdicts">
      <div class="verdict-buttons"><el-button type="success" :disabled="locked" @click="rateBoth('up')"><AppIcon name="up" />同时好评</el-button><el-button type="danger" :disabled="locked" @click="rateBoth('down')"><AppIcon name="down" />同时差评</el-button></div>
      <p v-if="count">已累计 {{ count }} 次对比</p>
    </div>
    <PlayerDialog ref="playerRef" /><FaceRatingDrawer ref="faceDrawerRef" :video="currentVideo" />
  </div>
</template>

<script setup>
import { computed, onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { api, errText } from '../api'
import { ui } from '../ui'
import PlayerDialog from '../components/PlayerDialog.vue'
import FaceRatingDrawer from '../components/FaceRatingDrawer.vue'

const pair = ref(null)
const strategy = ref('diverse')
const loading = ref(false)
const count = ref(0)
const playerRef = ref(null)
const faceDrawerRef = ref(null)
const currentVideo = ref(null)
const busy = ref(false)      // 提交及获取下一对期间共享锁
const locked = computed(() => busy.value || undoing.value || loading.value)
let requestId = ''
function newRequestId() {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, '0')).join('')
}
const undoing = ref(false)   // R12：撤销提交中

async function initialize() {
  try {
    const settings = (await api.get('/settings')).data.settings
    if (settings.prefer_isolated_training_pairs) strategy.value = 'isolated_training'
  } catch { /* 设置失败时保留 diverse 默认 */ }
  await load()
}

function playSide(side) {
  const f = pair.value?.[side]
  if (!f || !f.stream_url) {
    ElMessage.warning('该面容暂无可用视频流')
    return
  }
  playerRef.value?.open({
    title: f.video_filename,
    stream_url: f.stream_url,
    hls_url: f.hls_url,       // R8：移动端 HLS 会话
    stream_mode: f.stream_mode,
    duration: f.duration_sec,  // R10：真实总时长（进度条钉死不随缓冲增长）
    startAt: f.timestamp_sec,  // 跳到面容出现的时刻
  })
}

function openVideoFaces(side = 'a') {
  const face = pair.value?.[side]
  if (!face) return
  currentVideo.value = { id: face.video_id,
                         filename: face.video_filename,
                         identity_count: null }
  faceDrawerRef.value?.open()
}

async function load() {
  if (locked.value) return
  await fetchPair()
}

async function fetchPair() {
  loading.value = true
  try {
    const r = await api.get('/faces/pair', { params: { strategy: strategy.value } })
    pair.value = r.data
    requestId = newRequestId()
  } catch (e) {
    pair.value = null
    if (e?.response?.status !== 404) ElMessage.error(errText(e))
  } finally {
    loading.value = false
  }
  try {
    count.value = (await api.get('/ratings/stats')).data.pair_count
  } catch { /* 忽略统计失败 */ }
}

async function choose(winnerSide) {
  if (!pair.value || locked.value) return
  busy.value = true
  const current = pair.value
  const loserSide = winnerSide === 'a' ? 'b' : 'a'
  try {
    await api.post('/faces/pair/compare', {
      winner_id: current[winnerSide].id,
      loser_id: current[loserSide].id,
      request_id: `${requestId}-${winnerSide}`
    })
    pair.value = null
    await fetchPair()
  } catch (e) {
    ElMessage.error(errText(e))
  } finally {
    busy.value = false
  }
}

// R12：两张都不相上下/都不喜欢时，一次给两张同样的好评（或差评）——
// 等价于各写一条 thumbs 评分，然后自动换下一对。
async function rateBoth(verdict) {
  if (!pair.value || locked.value) return
  busy.value = true
  try {
    await api.post('/faces/pair/rate-both', {
      identity_ids: [pair.value.a.id, pair.value.b.id],
      verdict,
    })
    ElMessage.success(verdict === 'up' ? '已同时好评两张' : '已同时差评两张')
    pair.value = null
    await fetchPair()
  } catch (e) {
    ElMessage.error(errText(e))
  } finally {
    busy.value = false
  }
}

// R12：撤销最近一次对比/打分（跨页全局最近一条）。撤销的是对比时把这一对
// 重新摆出来供"重来"；撤销的是评分时提示到评分页重评。
async function undoLast() {
  if (locked.value) return
  undoing.value = true
  try {
    const r = await api.post('/faces/undo')
    if (r.data.kind === 'pair') {
      const [a, b] = await Promise.all([
        api.get(`/faces/${r.data.winner_id}`),
        api.get(`/faces/${r.data.loser_id}`),
      ])
      pair.value = { a: a.data, b: b.data }
      requestId = newRequestId()
      ElMessage.success('已撤销上次对比，这一对已重新摆出')
    } else {
      ElMessage.success('已撤销最近一次评分（评分页可重评该面容）')
      try { count.value = (await api.get('/ratings/stats')).data.pair_count } catch { /* 忽略 */ }
    }
  } catch (e) {
    if (e?.response?.status === 404) ElMessage.info('没有可撤销的记录')
    else ElMessage.error(errText(e))
  } finally {
    undoing.value = false
  }
}

onMounted(initialize)
</script>
