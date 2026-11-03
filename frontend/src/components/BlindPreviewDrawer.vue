<template>
  <el-drawer v-model="visible" title="无评分 · 本片面容预览" :size="ui.isMobile ? '100%' : '560px'" class="blind-preview-drawer">
    <p>仅预览面容和视频，关闭后继续选择。</p>
    <el-skeleton v-if="loading && !items.length" :rows="4" animated />
    <div class="blind-preview-grid">
      <div v-for="item in items" :key="item.id">
        <img :src="item.rep_thumb" alt="面容预览" />
        <el-button @click="play(item)">播放此处</el-button>
      </div>
    </div>
    <el-button v-if="hasMore" :loading="loading" @click="load">加载更多</el-button>
    <PlayerDialog ref="player" />
  </el-drawer>
</template>

<script setup>
import { ref } from 'vue'
import { ElMessage } from 'element-plus'
import { api, errText } from '../api'
import { ui } from '../ui'
import PlayerDialog from './PlayerDialog.vue'
const visible = ref(false), loading = ref(false), items = ref([]), hasMore = ref(false)
const player = ref(null)
let endpoint, page, generation = 0
async function open(id, selectedSide, previewEndpoint = null) {
  generation++
  endpoint = previewEndpoint || `/blind/pairs/${id}/preview/${selectedSide}`
  page = 1
  items.value = []; hasMore.value = false; visible.value = true
  await load()
}
async function load() {
  const current = generation
  loading.value = true
  try {
    const response = await api.get(endpoint, { params: { page } })
    if (current !== generation) return
    items.value.push(...response.data.items)
    hasMore.value = response.data.has_more
    page++
  } catch (error) {
    if (current === generation) ElMessage.error(errText(error))
  } finally {
    if (current === generation) loading.value = false
  }
}
function play(item) {
  player.value?.open({ title: item.video_filename, stream_url: item.stream_url,
    hls_url: item.hls_url, stream_mode: item.stream_mode,
    duration: item.duration_sec, startAt: item.timestamp_sec })
}
defineExpose({ open })
</script>

<style scoped>
.blind-preview-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 16px; }
img { width: 100%; aspect-ratio: 1; object-fit: cover; border-radius: 8px; }
</style>
