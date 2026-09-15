<template>
  <div style="max-width:900px; margin:0 auto">
    <el-card shadow="never" style="margin-bottom:16px">
      <template #header>工作目录</template>
      <div style="display:flex; gap:10px; margin-bottom:12px">
        <el-input v-model="newDir" placeholder="输入视频目录绝对路径，如 E:\videos"
                  @keyup.enter="addDir" />
        <el-button type="primary" @click="addDir">添加</el-button>
      </div>
      <el-tag v-for="d in workdirs" :key="d" closable style="margin:0 8px 8px 0"
              @close="removeDir(d)">{{ d }}</el-tag>
      <el-empty v-if="!workdirs.length" description="尚未添加工作目录" :image-size="60" />
    </el-card>

    <el-card shadow="never" style="margin-bottom:16px">
      <template #header>扫描与处理</template>
      <div style="display:flex; gap:12px">
        <el-button type="primary" :loading="starting" @click="runJob('/scan/start')">① 增量扫描目录</el-button>
        <el-button type="success" :loading="starting" @click="runJob('/process/start')">② 处理人脸（抽帧/检测/打分）</el-button>
        <span style="align-self:center; color:#909399; font-size:13px">
          处理耗时较长，可切到其他页，任务在后台执行
        </span>
      </div>
    </el-card>

    <el-card shadow="never">
      <template #header>
        <div style="display:flex; justify-content:space-between; align-items:center">
          <span>任务状态（每 2 秒自动刷新）</span>
          <el-button size="small" @click="loadJobs">手动刷新</el-button>
        </div>
      </template>
      <el-table :data="jobs" size="small">
        <el-table-column prop="id" label="#" width="60" />
        <el-table-column prop="type" label="类型" width="90" />
        <el-table-column prop="status" label="状态" width="100">
          <template #default="{ row }">
            <el-tag :type="row.status === 'done' ? 'success' : row.status === 'failed' ? 'danger'
                           : row.status === 'running' ? 'warning' : 'info'" effect="plain">
              {{ row.status }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="进度" width="160">
          <template #default="{ row }">
            <el-progress v-if="row.total" :percentage="Math.round(100 * row.done / row.total)" />
            <span v-else>—</span>
          </template>
        </el-table-column>
        <el-table-column label="结果 / 错误" min-width="300">
          <template #default="{ row }">
            <span v-if="row.result">{{ JSON.stringify(row.result) }}</span>
            <span v-else-if="row.error" style="color:#f56c6c">{{ row.error.slice(0, 120) }}</span>
            <span v-else>—</span>
          </template>
        </el-table-column>
        <el-table-column prop="created_at" label="创建时间" width="170" />
      </el-table>
    </el-card>
  </div>
</template>

<script setup>
import { onMounted, onUnmounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { api, errText } from '../api'

const workdirs = ref([])
const newDir = ref('')
const jobs = ref([])
const starting = ref(false)
let timer = null

async function loadDirs() {
  workdirs.value = (await api.get('/workdirs')).data.workdirs
}

async function addDir() {
  if (!newDir.value.trim()) return
  try {
    await api.post('/workdirs', { path: newDir.value.trim() })
    newDir.value = ''
    await loadDirs()
  } catch (e) {
    ElMessage.error(errText(e))
  }
}

async function removeDir(d) {
  try {
    await api.delete('/workdirs', { params: { path: d } })
    await loadDirs()
  } catch (e) {
    ElMessage.error(errText(e))
  }
}

async function runJob(url) {
  starting.value = true
  try {
    const r = await api.post(url)
    ElMessage.success(`任务 #${r.data.job.id} 已提交`)
    await loadJobs()
  } catch (e) {
    ElMessage.error(errText(e))
  } finally {
    starting.value = false
  }
}

async function loadJobs() {
  try {
    jobs.value = (await api.get('/jobs', { params: { limit: 15 } })).data.items
  } catch { /* 忽略轮询失败 */ }
}

onMounted(async () => {
  await loadDirs()
  await loadJobs()
  timer = setInterval(loadJobs, 2000)
})
onUnmounted(() => clearInterval(timer))
</script>
