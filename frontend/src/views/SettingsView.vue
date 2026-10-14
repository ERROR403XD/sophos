<template>
  <div class="settings-workspace">
    <el-card class="settings-panel" shadow="never" style="margin-bottom:16px">
      <template #header><div class="card-heading"><AppIcon name="blind" /><span>面容与处理</span></div></template>
      <div class="settings-grid">
        <div>
          <div class="settings-label">面容性别</div>
          <el-radio-group v-model="runtimeSettings.gender_selection">
            <el-radio-button value="female">仅女性</el-radio-button>
            <el-radio-button value="male">仅男性</el-radio-button>
            <el-radio-button value="all">全部</el-radio-button>
          </el-radio-group>
        </div>
        <div>
          <div class="settings-label">每批视频数</div>
          <el-input-number v-model="runtimeSettings.process_batch_size" :min="1" :max="50" />
        </div>
        <div>
          <div class="settings-label">每人面容上限（每视频，0 = 不限）</div>
          <el-input-number v-model="runtimeSettings.max_faces_per_person" :min="0" :max="500" />
        </div>
      </div>
    </el-card>

    <el-card class="automation-panel" shadow="never" style="margin-bottom:16px">
      <template #header><div class="card-heading"><AppIcon name="settings" /><span>自动化</span></div></template>
      <div class="settings-grid">
        <div>
          <div class="settings-label">自动扫描工作目录</div>
          <el-switch v-model="runtimeSettings.auto_scan_enabled" />
        </div>
        <div>
          <div class="settings-label">每日扫描时间</div>
          <el-time-picker v-model="runtimeSettings.auto_scan_time" value-format="HH:mm"
                          format="HH:mm" :disabled="!runtimeSettings.auto_scan_enabled"
                          style="width:120px" placeholder="时刻" />
        </div>
        <div>
          <div class="settings-label">自动处理面容</div>
          <el-switch v-model="runtimeSettings.auto_process_enabled" />
        </div>
        <div>
          <div class="settings-label">空闲时自动收缩数据库</div>
          <el-switch v-model="runtimeSettings.db_auto_vacuum_enabled" />
        </div>
        <div>
          <div class="settings-label">数据库空闲页阈值（MiB）</div>
          <el-input-number v-model="runtimeSettings.db_free_threshold_mb" :min="1" :max="10240" />
        </div>
        <div>
          <div class="settings-label">优先推送隔离训练对比</div>
          <el-switch v-model="runtimeSettings.prefer_isolated_training_pairs" />
          <div class="settings-help">优先选择未进入盲标注的身份，用于 E2-E4 隔离评估。</div>
        </div>
      </div>
      <el-divider style="margin:14px 0" />
      <el-button type="primary" :loading="saving" @click="save"><AppIcon name="save" />保存设置</el-button>
    </el-card>

    <el-card class="danger-panel" shadow="never">
      <template #header><div class="card-heading"><AppIcon name="warning" /><span>面容库重建</span></div></template>
      <el-alert type="warning" :closable="false" show-icon style="margin-bottom:12px">
        将按分批设置重跑全部视频，应用最新面容优选与性别设置。已训练模型文件保持不变；
        旧面容派生评分/对比会被替换，人工记录无法可靠映射到新面容 ID 时会被删除。
      </el-alert>
      <el-button type="danger" :loading="rebuilding" @click="rebuildFaces">重建面容库</el-button>
    </el-card>
  </div>
</template>

<script setup>
import { onMounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { api, errText } from '../api'

const runtimeSettings = reactive({
  process_batch_size: 4,
  max_faces_per_person: 5,
  auto_scan_enabled: false,
  auto_scan_time: '03:00',
  auto_process_enabled: false,
  db_auto_vacuum_enabled: true,
  db_free_threshold_mb: 128,
  prefer_isolated_training_pairs: true,
  gender_selection: 'female',
})
const saving = ref(false)
const rebuilding = ref(false)

async function load() {
  try {
    Object.assign(runtimeSettings, (await api.get('/settings')).data.settings)
  } catch (error) {
    ElMessage.error(errText(error))
  }
}

async function save() {
  saving.value = true
  try {
    Object.assign(runtimeSettings,
      (await api.put('/settings', { ...runtimeSettings })).data.settings)
    ElMessage.success('设置已保存')
  } catch (error) {
    ElMessage.error(errText(error))
  } finally {
    saving.value = false
  }
}

async function rebuildFaces() {
  try {
    await ElMessageBox.confirm(
      `将重跑全部视频并重建面容库；当前每批 ${runtimeSettings.process_batch_size} 个。任务可暂停/取消。继续？`,
      '重新进行人脸识别', { type: 'warning', confirmButtonText: '开始重建', cancelButtonText: '取消' })
  } catch {
    return
  }
  rebuilding.value = true
  try {
    const response = await api.post('/process/rebuild-faces')
    ElMessage.success(`重建任务 #${response.data.job.id} 已提交，共 ${response.data.total_videos} 个视频`)
  } catch (error) {
    ElMessage.error(errText(error))
  } finally {
    rebuilding.value = false
  }
}

onMounted(load)
</script>

<style>
.settings-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 16px; }
.settings-label { margin-bottom: 6px; font-size: 13px; color: #606266; }
.settings-help { margin-top: 6px; font-size: 12px; color: #909399; }
@media (max-width: 768px) { .settings-grid { grid-template-columns: 1fr; } }
</style>
