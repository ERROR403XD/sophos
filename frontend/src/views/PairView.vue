<template>
  <div style="text-align:center">
    <div style="margin-bottom:14px">
      <el-radio-group v-model="strategy" @change="load">
        <el-radio-button value="diverse">人物优先对比（推荐）</el-radio-button>
        <el-radio-button value="similar">相似分对比（更有区分度）</el-radio-button>
        <el-radio-button value="random">随机对比</el-radio-button>
      </el-radio-group>
      <el-button style="margin-left:12px" @click="load">换一对</el-button>
      <span v-if="count" style="margin-left:12px; color:#909399">已累计 {{ count }} 次对比</span>
    </div>

    <div v-if="loading">加载中…</div>
    <el-empty v-else-if="!pair" description="没有可对比的面容（全部对比完成，或面容库为空）" />

    <div v-else style="display:flex; justify-content:center; gap:24px; flex-wrap:wrap">
      <el-card v-for="side in ['a', 'b']" :key="side" shadow="hover"
               style="width:320px; cursor:pointer" @click="choose(side)">
        <img :src="pair[side].rep_thumb" style="height:300px; width:auto; max-width:280px; object-fit:contain; border-radius:8px" />
        <div style="margin-top:10px">
          <el-tag type="info" effect="plain">基础分 {{ pair[side].base_score ?? '—' }}</el-tag>
          <el-tag v-if="pair[side].female_prob_mean != null" type="info" effect="plain">
            女性 {{ Math.round(pair[side].female_prob_mean * 100) }}%
          </el-tag>
          <el-tag effect="plain">{{ pair[side].video_filename }}</el-tag>
        </div>
        <div style="margin-top:12px; color:#409eff">点选更好的一张</div>
      </el-card>
    </div>
  </div>
</template>

<script setup>
import { onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { api, errText } from '../api'

const pair = ref(null)
const strategy = ref('diverse')
const loading = ref(true)
const count = ref(0)

async function load() {
  loading.value = true
  try {
    const r = await api.get('/faces/pair', { params: { strategy: strategy.value } })
    pair.value = r.data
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
  if (!pair.value) return
  const loserSide = winnerSide === 'a' ? 'b' : 'a'
  try {
    await api.post('/faces/pair/compare', {
      winner_id: pair.value[winnerSide].id,
      loser_id: pair.value[loserSide].id
    })
    await load()
  } catch (e) {
    ElMessage.error(errText(e))
  }
}

onMounted(load)
</script>
