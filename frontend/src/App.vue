<template>
  <!-- Optional Login Gate when AUTH_ENABLED=true -->
  <div v-if="app.authChecked && app.authEnabled && !app.authenticated" class="min-h-screen flex items-center justify-center p-4">
    <div class="panel w-full max-w-sm p-6 space-y-5">
      <div class="flex items-center gap-3">
        <div class="logo-tile w-10 h-10 rounded-xl flex items-center justify-center">
          <AudioWaveform class="w-6 h-6" />
        </div>
        <div>
          <h1 class="text-lg font-bold text-gradient">Easy Music</h1>
          <p class="text-xs" style="color: var(--text-secondary)">已启用访问保护，请输入密码登录</p>
        </div>
      </div>
      <form @submit.prevent="doLogin" class="space-y-4">
        <input
          v-model="loginPassword"
          type="password"
          placeholder="输入访问密码"
          autofocus
          class="w-full px-3.5 py-2.5 rounded-xl text-sm outline-none"
          style="background: var(--bg-app); border: 1px solid var(--border-subtle); color: var(--text-primary)"
        />
        <p v-if="loginError" class="text-xs" style="color: var(--danger)">{{ loginError }}</p>
        <button type="submit" class="btn-primary w-full py-2.5 text-sm" :disabled="loggingIn">
          {{ loggingIn ? "登录中..." : "登录" }}
        </button>
      </form>
    </div>
  </div>

  <!-- Main Unified App Shell -->
  <div v-else class="min-h-screen flex flex-col md:flex-row relative">
    <!-- Dynamic blurred ambient cover-art backdrop when playing -->
    <div
      class="ambient-cover"
      :class="{ 'ambient-cover--visible': Boolean(player.currentTrack?.cover_url) }"
      :style="player.currentTrack?.cover_url ? { backgroundImage: `url(${player.currentTrack.cover_url})` } : {}"
      aria-hidden="true"
    />

    <!-- Desktop Left Sidebar (224px) -->
    <aside
      class="hidden md:flex md:flex-col md:w-56 shrink-0 sticky top-0 h-screen border-r select-none"
      style="background: var(--bg-sidebar); border-color: var(--border-subtle); backdrop-filter: blur(24px) saturate(160%); -webkit-backdrop-filter: blur(24px) saturate(160%)"
    >
      <div class="h-16 px-5 flex items-center gap-2.5">
        <div class="logo-tile w-9 h-9 rounded-xl flex items-center justify-center">
          <AudioWaveform class="w-5 h-5" />
        </div>
        <span class="font-bold text-base tracking-tight text-gradient">Easy Music</span>
      </div>

      <nav class="flex-1 px-3 py-2 space-y-1">
        <RouterLink
          v-for="item in navItems"
          :key="item.to"
          :to="item.to"
          class="nav-item flex items-center justify-between px-3 py-2.5 rounded-xl text-sm font-medium"
          :class="{ 'nav-item--active': route.path === item.to }"
        >
          <span class="flex items-center gap-3">
            <component :is="item.icon" class="w-4 h-4" />
            <span>{{ item.label }}</span>
          </span>
          <span
            v-if="item.badge && item.badge() > 0"
            class="px-1.5 py-0.5 text-[11px] font-semibold rounded-full"
            :style="
              item.badgeTone === 'amber'
                ? { background: 'var(--amber-soft)', color: 'var(--amber)' }
                : { background: 'var(--accent)', color: 'var(--accent-text)' }
            "
          >
            {{ item.badge() }}
          </span>
        </RouterLink>
      </nav>

      <!-- Settings pinned at bottom of left sidebar (§5.3) -->
      <div class="p-3 border-t space-y-2" style="border-color: var(--border-subtle); padding-bottom: 92px">
        <RouterLink
          to="/settings"
          class="nav-item flex items-center justify-between px-3 py-2.5 rounded-xl text-sm font-medium"
          :class="{ 'nav-item--active': route.path === '/settings' }"
        >
          <span class="flex items-center gap-3">
            <Settings class="w-4 h-4" />
            <span>音源与设置</span>
          </span>
          <span
            v-if="degradedSourceCount > 0"
            class="w-2 h-2 rounded-full"
            style="background: var(--amber)"
            title="有音源需要关注"
          />
        </RouterLink>
      </div>
    </aside>

    <!-- Main Content Column -->
    <div class="flex-1 flex flex-col min-w-0">
      <!-- Top Bar with Global Search (Ctrl/Cmd + K) -->
      <header
        class="sticky top-0 z-20 h-16 px-4 md:px-7 flex items-center justify-between gap-3 border-b"
        style="background: var(--glass-bg); backdrop-filter: blur(20px) saturate(160%); -webkit-backdrop-filter: blur(20px) saturate(160%); border-color: var(--border-subtle)"
      >
        <div class="flex items-center gap-2 md:hidden">
          <div class="logo-tile w-7 h-7 rounded-lg flex items-center justify-center">
            <AudioWaveform class="w-4 h-4" />
          </div>
          <span class="font-bold text-sm text-gradient">Easy Music</span>
        </div>

        <form @submit.prevent="onGlobalSearch" class="relative flex-1 min-w-0 max-w-xl">
          <Search class="w-4 h-4 absolute left-3.5 top-1/2 -translate-y-1/2" style="color: var(--text-muted)" />
          <input
            ref="globalSearchInput"
            v-model="globalQuery"
            type="text"
            placeholder="搜索歌曲、歌手、专辑，或直接粘贴歌单链接 (Ctrl+K)"
            class="em-input w-full pl-10 pr-3 sm:pr-16 py-2 rounded-xl text-sm outline-none"
            style="background: var(--bg-panel); border: 1px solid var(--border-subtle); color: var(--text-primary)"
          />
          <kbd
            class="hidden sm:inline-block absolute right-3 top-1/2 -translate-y-1/2 text-[11px] px-1.5 py-0.5 rounded"
            style="background: var(--bg-app); color: var(--text-muted); border: 1px solid var(--border-subtle)"
          >
            ⌘K
          </kbd>
        </form>

        <div class="flex items-center gap-2">
          <div
            v-if="downloads.totalSpeedBps > 0"
            class="hidden sm:flex items-center gap-1.5 px-2.5 py-1 rounded-lg text-xs font-medium"
            style="background: var(--accent-soft); color: var(--accent)"
          >
            <ArrowDown class="w-3.5 h-3.5" />
            <span>{{ formatBytes(downloads.totalSpeedBps) }}/s</span>
          </div>
          <div ref="themeMenuRoot" class="relative">
            <button
              type="button"
              @click="themeMenuOpen = !themeMenuOpen"
              class="px-2.5 py-2 rounded-xl btn-ghost inline-flex items-center gap-1.5 text-xs font-medium"
              :title="themeButtonTitle"
              :aria-label="themeButtonTitle"
              aria-haspopup="menu"
              :aria-expanded="themeMenuOpen"
            >
              <span class="relative inline-flex items-center justify-center">
                <Monitor v-if="app.themeMode === 'system'" class="w-4 h-4" />
                <Sun v-else-if="app.theme === 'light'" class="w-4 h-4" style="color: var(--amber)" />
                <Moon v-else class="w-4 h-4" style="color: var(--accent-2)" />
                <span
                  v-if="app.themeMode === 'schedule'"
                  class="absolute -right-1 -bottom-1 w-2 h-2 rounded-full ring-2"
                  style="background: var(--accent); --tw-ring-color: var(--bg-panel)"
                  aria-hidden="true"
                />
              </span>
              <span class="hidden sm:inline" style="color: var(--text-secondary)">{{ themeModeShortLabel }}</span>
            </button>

            <div
              v-if="themeMenuOpen"
              role="menu"
              aria-label="外观主题模式"
              class="theme-menu em-modal-card absolute right-0 mt-2 w-64 max-w-[calc(100vw-1.5rem)] p-2 z-50 space-y-1"
            >
              <div class="px-2.5 py-1 flex items-center justify-between text-[11px]" style="color: var(--text-muted)">
                <span>外观模式</span>
                <span>{{ app.theme === "light" ? "当前白天" : "当前黑夜" }}</span>
              </div>

              <button
                v-for="opt in themeModeOptions"
                :key="opt.value"
                type="button"
                role="menuitemradio"
                :aria-checked="app.themeMode === opt.value"
                @click="selectThemeMode(opt.value)"
                class="theme-option w-full px-2.5 py-2 rounded-xl flex items-center justify-between gap-2 text-left"
                :class="{ 'theme-option--active': app.themeMode === opt.value }"
              >
                <span class="flex items-center gap-2.5 min-w-0">
                  <component :is="opt.icon" class="w-4 h-4 shrink-0" />
                  <span class="min-w-0">
                    <span class="block text-xs font-semibold leading-tight">{{ opt.label }}</span>
                    <span class="block text-[11px] truncate mt-0.5" style="color: var(--text-muted)">
                      {{ opt.desc }}
                    </span>
                  </span>
                </span>
                <Check v-if="app.themeMode === opt.value" class="w-4 h-4 shrink-0" />
              </button>

              <!-- Quick schedule time controls when schedule mode is active -->
              <div
                v-if="app.themeMode === 'schedule'"
                class="mt-1.5 pt-2 px-2 pb-1 border-t space-y-2"
                style="border-color: var(--border-subtle)"
              >
                <div class="grid grid-cols-2 gap-2">
                  <label class="space-y-1 block">
                    <span class="block text-[11px]" style="color: var(--text-muted)">白天开始</span>
                    <input
                      type="time"
                      :value="app.themeSchedule.dayStart"
                      @change="onQuickScheduleChange('dayStart', $event)"
                      class="em-input w-full px-2 py-1 rounded-lg text-xs outline-none tabular-nums"
                      style="background: var(--bg-app); border: 1px solid var(--border-subtle); color: var(--text-primary)"
                    />
                  </label>
                  <label class="space-y-1 block">
                    <span class="block text-[11px]" style="color: var(--text-muted)">黑夜开始</span>
                    <input
                      type="time"
                      :value="app.themeSchedule.nightStart"
                      @change="onQuickScheduleChange('nightStart', $event)"
                      class="em-input w-full px-2 py-1 rounded-lg text-xs outline-none tabular-nums"
                      style="background: var(--bg-app); border: 1px solid var(--border-subtle); color: var(--text-primary)"
                    />
                  </label>
                </div>
                <p class="text-[11px] leading-snug" style="color: var(--text-muted)">
                  {{ app.nextScheduleSwitchText }}
                </p>
              </div>
            </div>
          </div>
          <RouterLink
            to="/settings"
            class="md:hidden p-2 rounded-lg"
            style="color: var(--text-secondary)"
            aria-label="音源与设置"
          >
            <Settings class="w-5 h-5" />
          </RouterLink>
        </div>
      </header>

      <!-- Route View with bottom clearance for MiniPlayer + Mobile Tab Bar -->
      <main class="flex-1 px-4 md:px-7 py-6 pb-40 md:pb-28 max-w-7xl w-full mx-auto">
        <RouterView v-slot="{ Component }">
          <Transition name="page" mode="out-in">
            <component :is="Component" :key="route.path" />
          </Transition>
        </RouterView>
      </main>
    </div>

    <!-- Mobile Bottom Tab Bar -->
    <nav
      class="md:hidden fixed bottom-0 left-0 right-0 z-30 h-14 grid grid-cols-5 border-t"
      style="background: var(--glass-bg); backdrop-filter: blur(24px) saturate(170%); -webkit-backdrop-filter: blur(24px) saturate(170%); border-color: var(--border-subtle); padding-bottom: env(safe-area-inset-bottom)"
    >
      <RouterLink
        v-for="item in navItems"
        :key="item.to"
        :to="item.to"
        class="tab-item flex flex-col items-center justify-center gap-0.5 text-[11px]"
        :class="{ 'tab-item--active': route.path === item.to }"
        :style="route.path === item.to ? { color: 'var(--accent)' } : { color: 'var(--text-muted)' }"
      >
        <component :is="item.icon" class="w-4 h-4" />
        <span>{{ item.shortLabel }}</span>
      </RouterLink>
    </nav>

    <!-- Persistent Bottom Mini-Player -->
    <MiniPlayer />

    <!-- Toast Notifications (Mobile-clamped top-layer popover="manual" with fallback & Undo support) -->
    <div
      ref="toastHost"
      popover="manual"
      role="region"
      aria-label="通知"
      class="em-toast-host"
      :class="{ 'em-toast-host--open': app.toasts.length > 0 }"
    >
      <div
        v-for="t in app.toasts"
        :key="t.id"
        class="em-toast-item pointer-events-auto panel px-3.5 py-2.5 sm:px-4 sm:py-3 flex items-start justify-between gap-2.5 shadow-xl text-sm"
        :style="{
          borderColor:
            t.type === 'error'
              ? 'var(--danger)'
              : t.type === 'warning'
              ? 'var(--amber)'
              : t.type === 'success'
              ? 'var(--accent)'
              : 'var(--border-strong)',
        }"
        @mouseenter="app.pauseToast(t.id)"
        @mouseleave="app.resumeToast(t.id)"
        @focusin="app.pauseToast(t.id)"
        @focusout="app.resumeToast(t.id)"
      >
        <span class="min-w-0 flex-1 break-words leading-snug">{{ t.message }}</span>
        <div class="flex items-center gap-1.5 shrink-0">
          <button
            v-if="t.actionLabel && t.onAction"
            type="button"
            @click="
              t.onAction();
              app.dismissToast(t.id);
            "
            class="text-xs font-semibold px-2 py-1 rounded-md"
            style="background: var(--accent-soft); color: var(--accent)"
          >
            {{ t.actionLabel }}
          </button>
          <button
            type="button"
            @click="onDismissToast(t.id)"
            class="p-1 rounded-md hover:bg-white/10"
            style="color: var(--text-muted)"
            aria-label="关闭通知"
          >
            <X class="w-3.5 h-3.5" />
          </button>
        </div>
      </div>
    </div>

    <!-- Screen reader fallback live region when document.ariaNotify() is unavailable -->
    <div class="sr-only" aria-live="polite" aria-atomic="true">{{ app.liveAnnouncement }}</div>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from "vue";
import { RouterLink, RouterView, useRoute, useRouter } from "vue-router";
import {
  ArrowDown,
  AudioWaveform,
  CalendarHeart,
  Check,
  Clock,
  Download,
  Library,
  ListPlus,
  Monitor,
  Moon,
  Search,
  Settings,
  Sun,
  X,
} from "lucide-vue-next";
import { api, formatBytes } from "./api/client";
import { useAppStore, type ThemeMode } from "./stores/app";
import { useDownloadsStore } from "./stores/downloads";
import { usePlayerStore } from "./stores/player";
import MiniPlayer from "./components/MiniPlayer.vue";

const route = useRoute();
const router = useRouter();
const app = useAppStore();
const downloads = useDownloadsStore();
const player = usePlayerStore();

const globalQuery = ref("");
const globalSearchInput = ref<HTMLInputElement | null>(null);
const toastHost = ref<HTMLElement | null>(null);
const themeMenuRoot = ref<HTMLElement | null>(null);
const themeMenuOpen = ref(false);
const loginPassword = ref("");
const loginError = ref("");
const loggingIn = ref(false);

const themeModeShortLabel = computed(() => {
  switch (app.themeMode) {
    case "schedule":
      return "定时";
    case "system":
      return "系统";
    case "light":
      return "白天";
    case "dark":
      return "黑夜";
  }
});

const themeButtonTitle = computed(() => {
  if (app.themeMode === "schedule") {
    return `主题：按时间自动（${app.nextScheduleSwitchText}）`;
  }
  if (app.themeMode === "system") {
    return `主题：跟随系统（当前${app.systemPrefersDark ? "黑夜" : "白天"}）`;
  }
  return app.themeMode === "light" ? "主题：白天模式（点击切换）" : "主题：黑夜模式（点击切换）";
});

const themeModeOptions = computed(() => [
  {
    value: "schedule" as ThemeMode,
    label: "按时间自动",
    desc: `${app.themeSchedule.dayStart}–${app.themeSchedule.nightStart} 白天`,
    icon: Clock,
  },
  {
    value: "light" as ThemeMode,
    label: "白天模式",
    desc: "始终明亮清透",
    icon: Sun,
  },
  {
    value: "dark" as ThemeMode,
    label: "黑夜模式",
    desc: "始终深邃护眼",
    icon: Moon,
  },
  {
    value: "system" as ThemeMode,
    label: "跟随系统",
    desc: `当前系统为${app.systemPrefersDark ? "深色" : "浅色"}`,
    icon: Monitor,
  },
]);

function selectThemeMode(mode: ThemeMode) {
  app.setThemeMode(mode);
  if (mode !== "schedule") {
    themeMenuOpen.value = false;
  }
}

function onQuickScheduleChange(field: "dayStart" | "nightStart", ev: Event) {
  const value = (ev.target as HTMLInputElement).value;
  if (!value) return;
  if (field === "dayStart") {
    app.setThemeSchedule(value, app.themeSchedule.nightStart);
  } else {
    app.setThemeSchedule(app.themeSchedule.dayStart, value);
  }
}

function onDocumentPointerDown(e: PointerEvent) {
  if (!themeMenuOpen.value) return;
  const target = e.target as Node | null;
  if (themeMenuRoot.value && target && !themeMenuRoot.value.contains(target)) {
    themeMenuOpen.value = false;
  }
}

const supportsNativePopover =
  typeof HTMLElement !== "undefined" && Object.hasOwn(HTMLElement.prototype, "popover");

function syncToastPopover(count: number) {
  const el = toastHost.value as (HTMLElement & { showPopover?: () => void; hidePopover?: () => void }) | null;
  if (!el || !supportsNativePopover) return;
  try {
    if (count > 0) {
      if (!el.matches(":popover-open")) el.showPopover?.();
    } else if (el.matches(":popover-open")) {
      el.hidePopover?.();
    }
  } catch {
    // Ignore transient DOM state errors
  }
}

watch(
  () => app.toasts.length,
  (count) => {
    nextTick(() => syncToastPopover(count));
  }
);

function onDismissToast(id: number) {
  const host = toastHost.value;
  const wasFocusedInside = Boolean(host && document.activeElement && host.contains(document.activeElement));
  app.dismissToast(id);
  if (wasFocusedInside) {
    nextTick(() => {
      const nextClose = host?.querySelector<HTMLButtonElement>('button[aria-label="关闭通知"]');
      nextClose?.focus();
    });
  }
}

const navItems = [
  { to: "/", label: "每日推荐", shortLabel: "推荐", icon: CalendarHeart },
  { to: "/search", label: "搜索发现", shortLabel: "搜索", icon: Search },
  { to: "/import", label: "导入与订阅", shortLabel: "导入", icon: ListPlus },
  {
    to: "/downloads",
    label: "下载中心",
    shortLabel: "下载",
    icon: Download,
    badge: () => downloads.activeCount || downloads.attentionCount,
    badgeTone: downloads.activeCount ? "accent" : "amber",
  },
  { to: "/library", label: "音乐库与工具", shortLabel: "曲库", icon: Library },
];

const degradedSourceCount = computed(
  () => app.sources.filter((s) => s.enabled && (s.status === "degraded" || s.status === "offline")).length
);

function onGlobalSearch() {
  const q = globalQuery.value.trim();
  if (!q) return;
  if (
    /^https?:\/\//i.test(q) ||
    q.includes("music.163.com") ||
    q.includes("y.qq.com") ||
    q.includes("kuwo.cn") ||
    q.includes("open.spotify.com") ||
    q.includes("youtube.com")
  ) {
    router.push({ path: "/import", query: { url: q } });
  } else {
    router.push({ path: "/search", query: { q } });
  }
}

async function doLogin() {
  loginError.value = "";
  loggingIn.value = true;
  try {
    const res = await api.post<{ token?: string }>("/api/auth/login", { password: loginPassword.value });
    if (res.token) api.setToken(res.token);
    app.authenticated = true;
    await initAuthenticatedData();
  } catch (e: any) {
    loginError.value = e?.message || "登录失败";
  } finally {
    loggingIn.value = false;
  }
}

async function initAuthenticatedData() {
  await Promise.all([downloads.fetchSnapshot(), app.fetchSources()]);
  downloads.connectSSE();
}

function onKeydown(e: KeyboardEvent) {
  if (e.key === "Escape" && themeMenuOpen.value) {
    themeMenuOpen.value = false;
    return;
  }
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
    e.preventDefault();
    globalSearchInput.value?.focus();
    globalSearchInput.value?.select();
  }
}

onMounted(async () => {
  window.addEventListener("keydown", onKeydown);
  document.addEventListener("pointerdown", onDocumentPointerDown);
  await app.checkAuth();
  if (app.authenticated) {
    await initAuthenticatedData();
  }
});

onUnmounted(() => {
  window.removeEventListener("keydown", onKeydown);
  document.removeEventListener("pointerdown", onDocumentPointerDown);
  downloads.disconnectSSE();
});
</script>
