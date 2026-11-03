<template>
  <div class="app-shell" :class="{ mobile: ui.isMobile }" @keydown.esc="menuOpen = false">
    <header v-if="ui.isMobile" class="app-topbar">
      <SophosBrand />
      <button class="menu-toggle" :aria-expanded="menuOpen" aria-controls="mobile-navigation"
              :aria-label="menuOpen ? '关闭导航' : '打开全部导航'" @click="menuOpen = !menuOpen">
        <AppIcon :name="menuOpen ? 'close' : 'menu'" />
      </button>
    </header>
    <div v-if="ui.isMobile && menuOpen" class="mobile-menu-mask" @click.self="menuOpen = false">
      <nav id="mobile-navigation" class="mobile-menu" aria-label="全部页面" @keydown.esc="menuOpen = false">
        <button v-for="t in TABS" :key="t.name" :class="{ active: tab === t.name }"
                :aria-current="tab === t.name ? 'page' : undefined" @click="tab = t.name; menuOpen = false">
          <AppIcon :name="t.name" /><span>{{ t.label }}</span>
        </button>
      </nav>
    </div>
    <main class="app-main">
      <template v-if="!ui.isMobile">
        <div class="nav-brand"><SophosBrand /></div>
        <span class="nav-edition">{{ edition }}</span>
        <el-tabs v-model="tab" type="border-card" class="workspace-tabs">
          <el-tab-pane v-for="t in TABS" :key="t.name" :label="t.label" :name="t.name">
            <div class="workspace-page" :class="'page-' + t.name">
              <PageHeading :page="t.name" />
              <component :is="t.comp" />
            </div>
          </el-tab-pane>
        </el-tabs>
      </template>
      <div v-else class="workspace-page" :class="'page-' + tab">
        <PageHeading :page="tab" />
        <KeepAlive><component :is="activeComp" /></KeepAlive>
      </div>
    </main>
    <footer class="app-footer"><span>Sophos <span class="footer-edition">{{ edition }}</span></span></footer>
    <nav v-if="ui.isMobile" class="app-tabbar" aria-label="常用页面">
      <button v-for="t in TABS.filter(t => ['rate', 'pair', 'videos', 'tasks'].includes(t.name))"
              :key="t.name" class="tab-item" :class="{ active: tab === t.name }"
              :aria-current="tab === t.name ? 'page' : undefined" @click="tab = t.name; menuOpen = false">
        <AppIcon :name="t.name" /><span>{{ t.label }}</span>
      </button>
      <button class="tab-item" :class="{ active: !['rate', 'pair', 'videos', 'tasks'].includes(tab) }"
              :aria-expanded="menuOpen" aria-controls="mobile-navigation" @click="menuOpen = !menuOpen">
        <AppIcon name="grid" /><span>更多</span>
      </button>
    </nav>
    <div v-if="ui.loginVisible" class="login-mask" role="dialog" aria-modal="true" aria-labelledby="login-title">
      <div class="login-card">
        <SophosBrand />
        <h2 id="login-title">登录</h2>
        <el-input v-model="password" type="password" size="large" show-password
                  placeholder="访问密码" aria-label="访问密码" @keyup.enter="doLogin" />
        <el-button type="primary" size="large" class="login-submit" :loading="logging" @click="doLogin">登录 <AppIcon name="arrow" /></el-button>
        <div v-if="loginError" class="login-error" role="alert">{{ loginError }}</div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { computed, onMounted, onBeforeUnmount, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import RateView from './views/RateView.vue'
import PairView from './views/PairView.vue'
import BlindView from './views/BlindView.vue'
import VideosView from './views/VideosView.vue'
import TasksView from './views/TasksView.vue'
import ShadowView from './views/ShadowView.vue'
import TrainView from './views/TrainView.vue'
import AnalyzeView from './views/AnalyzeView.vue'
import SettingsView from './views/SettingsView.vue'
import { ui } from './ui'
import { login, probeAuth } from './api'

const TABS = [
  { name: 'rate', label: '评分', icon: '⭐', comp: RateView },
  { name: 'pair', label: '日常偏好', icon: '⚖️', comp: PairView },
  { name: 'blind', label: '历史回归', icon: '🫥', comp: BlindView },
  { name: 'videos', label: '视频库', icon: '🎬', comp: VideosView },
  { name: 'analyze', label: '分析', icon: '🔍', comp: AnalyzeView },
  { name: 'train', label: '更新', icon: '🧠', comp: TrainView },
  { name: 'shadow', label: '对照', icon: '🌗', comp: ShadowView },
  { name: 'tasks', label: '任务', icon: '📋', comp: TasksView },
  { name: 'settings', label: '设置', icon: '⚙️', comp: SettingsView },
]

const storedTab = sessionStorage.getItem('sophos.activeTab')
const tab = ref(TABS.some(t => t.name === storedTab) ? storedTab : 'pair')
const activeComp = computed(() => TABS.find(t => t.name === tab.value)?.comp)

const menuOpen = ref(false)
const edition = import.meta.env.VITE_SOPHOS_EDITION || '本地视频工作台'

const password = ref('')
const logging = ref(false)
const loginError = ref('')

async function doLogin() {
  if (!password.value) return
  logging.value = true
  loginError.value = ''
  try {
    await login(password.value)
    password.value = ''
    ElMessage.success('已登录')
    location.reload()  // 整页刷新：所有视图带 Cookie 重新拉取
  } catch (e) {
    loginError.value = e?.response?.data?.message || '密码错误'
  } finally {
    logging.value = false
  }
}

// 会话过期/改密码后重新登录成功 → reload 会整页重载；这里兜底隐藏登录层
watch(() => ui.authed, (v) => { if (v) ui.loginVisible = false })

function saveTab() { sessionStorage.setItem('sophos.activeTab', tab.value) }
watch(tab, saveTab)

onMounted(probeAuth)
</script>
