<template>
  <div>
    <div style="margin-bottom:12px; display:flex; gap:12px; align-items:center">
      <el-input v-model="q" placeholder="按文件名搜索" clearable style="width:240px" @input="load" />
      <el-select v-model="status" clearable placeholder="状态" style="width:140px" @change="load">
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
      <el-table-column label="状态" prop="status" width="110">
        <template #default="{ row }">
          <el-tag :type="row.status === 'done' ? 'success' : row.status === 'failed' ? 'danger' : 'info'"
                  effect="plain">{{ row.status }}</el-tag>
        </template>
      </el-table-column>
      <el-table-column label="时长" prop="duration_sec" width="90">
        <template #default="{ row }">{{ row.duration_sec ? Math.round(row.duration_sec) + 's' : '—' }}</template>
      </el-table-column>
    </el-table>

    <el-pagination style="margin-top:14px; justify-content:flex-end"
      layout="prev, pager, next, sizes, total"
      :total="total" v-model:current-page="page" v-model:page-size="pageSize"
      :page-sizes="[20, 50, 100]" @current-change="load" @size-change="load" />

    <el-dialog v-model="player.open" :title="player.title" width="860px" @close="closePlayer">
      <video v-if="player.src" :src="player.src" controls autoplay
             style="width:100%; max-height:70vh; background:#000"></video>
    </el-dialog>
  </div>
</template>

<script setup>
import { onMounted, reactive, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { api, errText } from '../api'

const items = ref([])
const total = ref(0)
const loading = ref(false)
const q = ref('')
const status = ref('')
const page = ref(1)
const pageSize = ref(20)
const player = reactive({ open: false, src: '', title: '' })

function scoreType(s) {
  return s >= 70 ? 'success' : s >= 40 ? 'warning' : 'info'
}

async function load() {
  loading.value = true
  try {
    const r = await api.get('/videos', {
      params: { page: page.value, page_size: pageSize.value, q: q.value || undefined,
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
  player.src = `/api/videos/${row.id}/stream`
  player.open = true
  // 格式不支持时给出提示（video 标签自身也会失败）
  try {
    await api.head(player.src)
  } catch (e) {
    if (e?.response?.status === 415) {
      ElMessage.warning('该格式（mkv/avi 等）暂不支持在线播放')
      closePlayer()
    }
  }
}

function closePlayer() {
  player.open = false
  player.src = ''
}

onMounted(load)
</script>
