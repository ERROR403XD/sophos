<template>
  <div class="pair-workspace">
    <div class="surface pair-toolbar">
      <div class="toolbar-field">
        <span class="field-label">日常偏好</span>
        <el-radio-group v-model="mode" :disabled="locked || !!pendingChoice || recoveryBlocked" @change="changeSelection">
          <el-radio-button value="single">喜欢 / 不喜欢</el-radio-button>
          <el-radio-button value="pair">更喜欢哪一个</el-radio-button>
        </el-radio-group>
      </div>
      <div class="toolbar-actions">
        <el-select v-if="mode === 'pair'" v-model="source" :disabled="locked || !!pendingChoice" class="source-select" @change="changeSelection">
          <el-option label="随机" value="random" />
          <el-option label="多样性" value="diverse" />
        </el-select>
        <el-button :disabled="locked || !!pendingChoice" :loading="undoing" @click="undoLast"><AppIcon name="undo" />撤销上次操作</el-button>
      </div>
    </div>
    <p class="feedback-help">作答时不显示模型分数。跳过和看不清不是不喜欢，差不多不是同时好评。</p>
    <el-alert v-if="pendingChoice" type="warning" :closable="false" title="上次提交尚未确认；重试同一操作不会重复记录。">
      <el-button :loading="busy" :disabled="locked" @click="submit(pendingChoice.answer, pendingChoice.score)">重试提交</el-button>
    </el-alert>
    <el-skeleton v-if="loading" class="surface loading-surface" :rows="8" animated />
    <el-empty v-else-if="!exposure" class="surface empty-surface" description="当前抽样中暂无可用面容">
      <el-button :disabled="locked" @click="recoveryBlocked ? initialize() : fetchExposure()">{{ recoveryBlocked ? '重试恢复上次操作' : '重新抽样' }}</el-button>
    </el-empty>
    <template v-else>
      <div class="pair-grid" :class="{ mobile: ui.isMobile, 'single-grid': exposure.mode === 'single' }">
        <el-card v-for="side in sides" :key="`${exposure.id}-${side}`" shadow="hover" class="pair-card">
          <div class="pair-portrait">
            <img :src="exposure[side].rep_thumb" class="pair-face-img" :alt="side === 'left' ? 'A 侧面容' : 'B 侧面容'"
                 @load="loaded[side] = true" @error="imageError = true" />
            <span v-if="exposure.mode === 'pair'" class="pair-letter">{{ side === 'left' ? 'A' : 'B' }}</span>
          </div>
          <div class="pair-card-info">
            <div class="pair-filename" :title="exposure[side].video_filename">{{ exposure[side].video_filename }}</div>
            <div class="pair-metadata">
              <el-button type="primary" plain :disabled="locked" @click="playSide(side)"><AppIcon name="play" />播放</el-button>
              <el-button plain :disabled="locked" @click="openVideoFaces(side)">{{ exposure.mode === 'pair' ? (side === 'left' ? 'A 侧面容' : 'B 侧面容') : '本片面容' }}</el-button>
            </div>
          </div>
        </el-card>
      </div>
      <p v-if="imageError" role="alert">图片不可用；可以跳过或记录看不清，不会写入喜恶标签。</p>
      <div class="pair-verdicts">
        <div v-if="exposure.mode === 'single'" class="verdict-buttons">
          <el-button type="success" :disabled="!canJudge" @click="submit('like')"><AppIcon name="up" />喜欢</el-button>
          <el-button type="danger" :disabled="!canJudge" @click="submit('dislike')"><AppIcon name="down" />不喜欢</el-button>
        </div>
        <div v-else class="verdict-buttons">
          <el-button type="primary" :disabled="!canJudge" @click="submit('prefer_left')">更喜欢 A</el-button>
          <el-button type="primary" plain :disabled="!canJudge" @click="submit('prefer_right')">更喜欢 B</el-button>
          <el-button :disabled="!canJudge" @click="submit('tie')">差不多</el-button>
          <el-button type="success" plain :disabled="!canJudge" @click="submit('both_like')">同时喜欢</el-button>
          <el-button type="danger" plain :disabled="!canJudge" @click="submit('both_dislike')">同时不喜欢</el-button>
        </div>
        <div class="verdict-buttons">
          <el-button :disabled="locked || !!pendingChoice" @click="submit('unclear')">看不清</el-button>
          <el-button :disabled="locked || !!pendingChoice" @click="submit('skip')">跳过</el-button>
        </div>
        <details v-if="exposure.mode === 'single'">
          <summary>可选：数字评分</summary>
          <el-input-number v-model="numericScore" :min="1" :max="10" :disabled="!canJudge" />
          <el-button :disabled="!canJudge" @click="submit('score', numericScore)">保存数字分</el-button>
        </details>
        <p v-if="count">本页已记录 {{ count }} 次操作；反馈不等于模型已更新。</p>
      </div>
    </template>
    <PlayerDialog ref="playerRef" />
    <BlindPreviewDrawer ref="previewRef" />
  </div>
</template>

<script setup>
import { computed, onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { api, errText } from '../api'
import { ui } from '../ui'
import PlayerDialog from '../components/PlayerDialog.vue'
import BlindPreviewDrawer from '../components/BlindPreviewDrawer.vue'

const storageKey = 'sophos-preference-pending-v1'
const exposure = ref(null), mode = ref('single'), source = ref('random')
const loading = ref(false), busy = ref(false), undoing = ref(false)
const count = ref(0), numericScore = ref(5), pendingChoice = ref(null)
const loaded = ref({}), imageError = ref(false)
const recoveryBlocked = ref(false)
const playerRef = ref(null), previewRef = ref(null)
const locked = computed(() => busy.value || loading.value || undoing.value)
const sides = computed(() => exposure.value?.mode === 'pair' ? ['left', 'right'] : ['left'])
const canJudge = computed(() => !locked.value && !pendingChoice.value && !imageError.value && sides.value.every(side => loaded.value[side]))

function persist() {
  try {
    if (exposure.value) sessionStorage.setItem(storageKey, JSON.stringify({ id: exposure.value.id, choice: pendingChoice.value }))
    else sessionStorage.removeItem(storageKey)
  } catch {}
}

function display(item) {
  exposure.value = item
  loaded.value = {}
  imageError.value = false
  persist()
}

async function fetchExposure() {
  loading.value = true
  try {
    const response = await api.post('/preference/exposures', { mode: mode.value, source: mode.value === 'single' ? 'random' : source.value })
    display(response.data)
  } catch (error) {
    exposure.value = null
    persist()
    if (error?.response?.status !== 404) ElMessage.error(errText(error))
  } finally {
    loading.value = false
  }
}

async function initialize() {
  recoveryBlocked.value = false
  let saved
  try { saved = JSON.parse(sessionStorage.getItem(storageKey) || 'null') } catch {}
  if (saved?.id) {
    loading.value = true
    try {
      const response = await api.get(`/preference/exposures/${saved.id}`)
      if (response.data.status === 'pending') {
        mode.value = response.data.mode
        source.value = response.data.source === 'diverse' ? 'diverse' : 'random'
        pendingChoice.value = saved.choice || null
        display(response.data)
        return
      }
    } catch (error) {
      if (!error?.response || error.response.status >= 500) {
        recoveryBlocked.value = true
        ElMessage.error('暂时无法恢复上次操作，请连接恢复后刷新页面')
        return
      }
    } finally {
      loading.value = false
    }
  }
  await fetchExposure()
}

async function submit(answer, score = null) {
  if (!exposure.value || locked.value) return
  busy.value = true
  pendingChoice.value = { answer, score }
  persist()
  try {
    const result = await api.post(`/preference/exposures/${exposure.value.id}/answer`, { answer, score })
    if (!result.data.undone) count.value++
    pendingChoice.value = null
    exposure.value = null
    persist()
    await fetchExposure()
  } catch (error) {
    ElMessage.error(errText(error))
    if (error?.response?.status === 409) {
      try {
        const current = await api.get(`/preference/exposures/${exposure.value.id}`)
        if (current.data.status !== 'pending') {
          pendingChoice.value = null
          exposure.value = null
          persist()
          await fetchExposure()
        } else {
          pendingChoice.value = null
          imageError.value = true
          persist()
        }
      } catch {}
    } else if (error?.response?.status === 400 || error?.response?.status === 422) {
      pendingChoice.value = null
      persist()
    }
  } finally {
    busy.value = false
  }
}

async function changeSelection() {
  if (exposure.value) await submit('skip')
  else await fetchExposure()
}

function playSide(side) {
  const item = exposure.value?.[side]
  if (!item?.stream_url) return
  playerRef.value?.open({ title: item.video_filename, stream_url: item.stream_url,
    hls_url: item.hls_url, stream_mode: item.stream_mode, duration: item.duration_sec, startAt: item.timestamp_sec })
}

function openVideoFaces(side) {
  if (!exposure.value) return
  previewRef.value?.open(exposure.value.id, side, `/preference/exposures/${exposure.value.id}/preview/${side}`)
}

async function undoLast() {
  if (locked.value || pendingChoice.value) return
  undoing.value = true
  try {
    await api.post('/faces/undo')
    ElMessage.success('已撤销整次操作；重试旧请求不会重新写入')
  } catch (error) {
    if (error?.response?.status === 404) ElMessage.info('没有可撤销的记录')
    else ElMessage.error(errText(error))
  } finally {
    undoing.value = false
  }
}

onMounted(initialize)
</script>

<style scoped>
.source-select { width: 130px; }
.single-grid { grid-template-columns: minmax(0, 520px); justify-content: center; }
.feedback-help { color: var(--el-text-color-secondary); margin: 12px 0; }
.verdict-buttons { display: flex; flex-wrap: wrap; justify-content: center; gap: 8px; margin: 10px 0; }
.verdict-buttons .el-button { margin-left: 0; }
details { text-align: center; margin: 14px 0; }
summary { cursor: pointer; margin-bottom: 10px; }
</style>
