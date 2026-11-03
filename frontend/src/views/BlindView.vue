<template>
  <div class="blind-workspace">
    <div class="toolbar surface">
      <div>
        <h2>历史回归批次</h2>
        <p>旧答案继续保留作回归检查；日常反馈请使用“日常偏好”，无需反复生成批次。</p>
      </div>
      <div class="actions">
        <details>
        <summary>高级：生成回归批次</summary>
        <el-input-number v-model="pairCount" :min="1" :max="500" />
        <el-select v-model="strategy" class="strategy-select">
          <el-option label="随机" value="random" />
          <el-option label="分层" value="stratified" />
        </el-select>
        <el-button type="primary" :loading="creating" @click="createSession">
          生成批次
        </el-button>
        </details>
        <el-button :disabled="!sessionId" @click="loadSessions">刷新</el-button>
      </div>
    </div>

    <el-alert v-if="sessions.length && !pair" type="info" :closable="false"
              title="未完成批次" class="session-list">
      <div v-for="item in sessions" :key="item.id" class="session-row">
        <span>#{{ item.id }} · {{ item.status }}</span>
        <span>{{ item.progress.answered + item.progress.skipped }}/{{ item.progress.total }}</span>
        <el-button size="small" :type="item.id === sessionId ? 'primary' : 'default'"
                   @click="selectSession(item.id)">继续</el-button>
      </div>
    </el-alert>

    <el-skeleton v-if="loading" :rows="4" animated />
    <el-empty v-else-if="!pair" description="暂无待标注对比" />
    <template v-else>
      <div class="blind-pair-grid" :class="{ mobile: ui.isMobile }">
        <el-card v-for="side in ['left', 'right']" :key="side" class="blind-card" shadow="hover"
                 @click="openVideoFaces(side)" tabindex="0" role="button" :aria-label="side === 'left' ? 'A 侧本片面容' : 'B 侧本片面容'" @keydown.enter.self="openVideoFaces(side)">
          <div class="blind-portrait"><img :src="pair[side].rep_thumb" class="blind-img" alt="盲标注面容" /><span class="pair-letter">{{ side === 'left' ? 'A' : 'B' }}</span></div>
          <div class="meta">
            <el-tag v-if="pair[side].video_filename" type="info" effect="plain" class="video-tag">
              {{ pair[side].video_filename }}
            </el-tag>
            <el-tag type="success" effect="plain">本片面容</el-tag>
          </div>
        </el-card>
      </div>
      <div class="answer-bar">
        <el-button type="primary" :disabled="answering" @click="answer('prefer_left')">
          偏左
        </el-button>
        <el-button type="primary" plain :disabled="answering" @click="answer('prefer_right')">
          偏右
        </el-button>
        <el-button :disabled="answering" @click="answer('tie')">差不多</el-button>
        <el-button type="warning" plain :disabled="answering" @click="answer('unclear')">
          看不清
        </el-button>
        <el-button type="info" plain :disabled="answering" @click="answer('skip')">
          跳过
        </el-button>
      </div>
      <div class="progress">
        剩余 {{ progress.pending }} / {{ progress.total }}；已答 {{ progress.answered }}；
        跳过 {{ progress.skipped }}
      </div>
    </template>

    <BlindPreviewDrawer ref="faceDrawerRef" />
  </div>
</template>

<script setup>
import { onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { api, errText } from '../api'
import { ui } from '../ui'
import BlindPreviewDrawer from '../components/BlindPreviewDrawer.vue'

const pairCount = ref(100)
const strategy = ref('random')
const sessions = ref([])
const sessionId = ref(null)
const pair = ref(null)
const progress = ref({ total: 0, pending: 0, answered: 0, skipped: 0 })
const loading = ref(false)
const creating = ref(false)
const answering = ref(false)
const faceDrawerRef = ref(null)
async function loadSessions() {
  loading.value = true
  try {
    const response = await api.get('/blind/sessions')
    sessions.value = response.data.items
    const active = sessions.value.find(item => item.status === 'active')
    if (!sessionId.value && active) await selectSession(active.id)
  } catch (error) {
    ElMessage.error(errText(error))
  } finally {
    loading.value = false
  }
}

async function createSession() {
  creating.value = true
  try {
    const response = await api.post('/blind/sessions', {
      pair_count: pairCount.value,
      strategy: strategy.value,
    })
    await selectSession(response.data.id)
    await loadSessions()
    ElMessage.success('已生成独立盲标注批次')
  } catch (error) {
    ElMessage.error(errText(error))
  } finally {
    creating.value = false
  }
}

async function selectSession(id) {
  sessionId.value = id
  await loadNext()
}

async function loadNext() {
  if (!sessionId.value) return
  loading.value = true
  try {
    const response = await api.get(`/blind/sessions/${sessionId.value}/next`)
    pair.value = response.data.pair
    progress.value = response.data.session.progress
  } catch (error) {
    pair.value = null
    ElMessage.error(errText(error))
  } finally {
    loading.value = false
  }
}

async function answer(value) {
  if (!pair.value || answering.value) return
  answering.value = true
  try {
    await api.post(`/blind/pairs/${pair.value.id}/answer`, { answer: value })
    await loadNext()
  } catch (error) {
    ElMessage.error(errText(error))
  } finally {
    answering.value = false
  }
}

function openVideoFaces(side) {
  if (!pair.value) return
  faceDrawerRef.value?.open(pair.value.id, side)
}

onMounted(loadSessions)
</script>

<script>
export default { name: 'BlindView' }
</script>

<style scoped>
.toolbar { display: flex; justify-content: space-between; gap: 16px; align-items: flex-start; }
.hint { margin-top: 4px; color: #909399; font-size: 13px; }
.actions { display: flex; align-items: center; gap: 8px; }
.strategy-select { width: 96px; }
.session-list { margin-top: 16px; }
.session-row { display: flex; align-items: center; gap: 12px; padding: 4px 0; }
.blind-pair-grid { margin-top: 20px; display: flex; justify-content: center; gap: 24px; flex-wrap: wrap; }
.blind-card { flex: 0 1 460px; max-width: 100%; cursor: pointer; }
.blind-img { width: 100%; height: auto; aspect-ratio: 1; object-fit: cover; border-radius: 8px; }
.meta { margin-top: 10px; display: flex; justify-content: center; gap: 6px; flex-wrap: wrap; }
.video-tag { max-width: 100%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.answer-bar { margin-top: 18px; display: flex; justify-content: center; gap: 8px; flex-wrap: wrap; }
.progress { margin-top: 8px; text-align: center; color: #909399; font-size: 13px; }
@media (max-width: 768px) {
  .toolbar { flex-direction: column; }
  .actions { width: 100%; flex-wrap: wrap; }
  .blind-pair-grid { flex-direction: column; align-items: center; gap: 16px; }
  .blind-card { flex-basis: min(92vw, 420px); }
  .blind-img { max-height: 42vh; }
}
</style>
