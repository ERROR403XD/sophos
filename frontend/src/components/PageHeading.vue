<template>
  <header class="page-heading">
    <div class="page-heading-icon"><AppIcon :name="page" /></div>
    <div>
      <h1>{{ titles[page] }}</h1>
    </div>
  </header>
</template>

<script setup>
defineProps({ page: String })
const titles = {
  rate: '面容评分', pair: 'A / B 对比', blind: '盲标注', videos: '视频库',
  analyze: '外部分析', train: '个性化训练', shadow: '提取对照', tasks: '任务中心', settings: '设置',
}
</script>
