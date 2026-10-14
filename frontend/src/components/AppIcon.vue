<template>
  <svg class="app-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"
       stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <path v-for="(d, i) in (paths[name] || paths.grid)" :key="i" :d="d" />
  </svg>
</template>

<script setup>
defineProps({ name: { type: String, default: 'grid' } })
const paths = {
  rate: ['m12 3 2.8 5.7 6.2.9-4.5 4.4 1.1 6.2-5.6-3-5.6 3 1.1-6.2L3 9.6l6.2-.9L12 3Z'],
  pair: ['M4 4h6v16H4zM14 4h6v16h-6z', 'm7 9-2 3 2 3m10-6 2 3-2 3'],
  blind: ['M3 8V4h4m10 0h4v4M3 16v4h4m10 0h4v-4', 'M8 12h8m-4-4v8'],
  videos: ['M4 4h16v16H4z', 'm10 8 6 4-6 4V8Z'],
  analyze: ['M10 3a7 7 0 1 0 0 14 7 7 0 0 0 0-14Zm5 12 6 6', 'M7 10h6m-3-3v6'],
  train: ['M3 6c0-4 18-4 18 0s-18 4-18 0Zm0 0v6c0 4 18 4 18 0V6', 'M3 12v6c0 4 18 4 18 0v-6'],
  shadow: ['M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18Zm0 0v18', 'M15 6v12m3-9v6'],
  tasks: ['M8 4H5v17h14V4h-3M8 2h8v5H8z', 'm8 13 2 2 5-5m-7 8h7'],
  settings: ['M9 3h6l1 3 3 1 2 5-2 5-3 1-1 3H9l-1-3-3-1-2-5 2-5 3-1 1-3Z', 'M12 8a4 4 0 1 0 0 8 4 4 0 0 0 0-8Z'],
  menu: ['M4 6h16M4 12h16M4 18h16'],
  close: ['m6 6 12 12M6 18 18 6'],
  grid: ['M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z'],
  folder: ['M3 7V5h6l2 3h10v12H3V7Z'],
  refresh: ['M20 7a8 8 0 1 0 0 10M20 3v5h-5'],
  play: ['m8 4 13 8-13 8V4Z'],
  skip: ['m4 5 10 7-10 7V5Zm14 0v14'],
  undo: ['m8 3-5 5 5 5M3 8h11a6 6 0 0 1 0 12h-3'],
  up: ['M7 10v11H3V10h4Zm0 0 5-8c3 0 2 5 2 7h6l1 3-3 9H7'],
  down: ['M7 14V3H3v11h4Zm0 0 5 8c3 0 2-5 2-7h6l1-3-3-9H7'],
  upload: ['M12 16V3m-5 5 5-5 5 5M4 15v6h16v-6'],
  clock: ['M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18Zm0 4v5l4 2'],
  warning: ['m12 3 10 18H2L12 3Zm0 6v5m0 3v.1'],
  save: ['M4 3h13l4 4v14H3V3h1Zm3 0v6h9V3M7 21v-8h10v8'],
  arrow: ['M4 12h16m-6-6 6 6-6 6'],
}
</script>
