<template>
  <el-container style="min-height: 100vh; background: #f5f7fa">
    <el-header style="background:#1f2d3d; color:#fff; display:flex; align-items:center; gap:16px">
      <span style="font-size:20px; font-weight:600">Sophos</span>
      <span style="opacity:.7; font-size:13px">视频面容评分系统</span>
    </el-header>
    <el-main>
      <el-tabs v-model="tab" type="border-card">
        <el-tab-pane label="评分" name="rate"><RateView /></el-tab-pane>
        <el-tab-pane label="对比" name="pair"><PairView /></el-tab-pane>
        <el-tab-pane label="视频库" name="videos"><VideosView /></el-tab-pane>
        <el-tab-pane label="训练" name="train"><TrainView /></el-tab-pane>
        <el-tab-pane label="任务与设置" name="tasks"><TasksView /></el-tab-pane>
      </el-tabs>
    </el-main>
  </el-container>
</template>

<script setup>
import { ref } from 'vue'
import RateView from './views/RateView.vue'
import PairView from './views/PairView.vue'
import VideosView from './views/VideosView.vue'
import TasksView from './views/TasksView.vue'
import TrainView from './views/TrainView.vue'

const tab = ref('rate')
</script>
