<template>
  <div class="space-y-6">
    <!-- Background Scan Progress Banner (§5.3) -->
    <div
      v-if="downloads.scanState.running"
      class="panel px-4 py-3 flex items-center justify-between gap-3 text-sm"
      style="border-color: var(--accent)"
    >
      <div class="flex items-center gap-2.5">
        <Loader2 class="w-4 h-4 animate-spin" style="color: var(--accent)" />
        <span>
          后台曲库扫描中：已发现 {{ downloads.scanState.discovered }} 首，已处理 {{ downloads.scanState.processed }} 首
        </span>
      </div>
      <span class="text-xs" style="color: var(--text-secondary)">可继续搜索或导入歌单</span>
    </div>

    <!-- Empty Library First-Run Onboarding (§5.3 / P0) -->
    <div v-if="!loading && data.library_tracks === 0 && !data.items.length" class="panel hero-card p-8 md:p-12 text-center space-y-5 relative overflow-hidden">
      <div class="logo-tile w-16 h-16 mx-auto rounded-2xl flex items-center justify-center relative z-10">
        <AudioWaveform class="w-8 h-8" />
      </div>
      <div class="space-y-1.5 max-w-md mx-auto relative z-10">
        <h1 class="text-2xl font-bold text-gradient">欢迎使用 Easy Music</h1>
        <p class="text-sm" style="color: var(--text-secondary)">
          你的本地曲库目前为空。先搜索下载几首喜欢的歌，或导入已有歌单 / 扫描 NAS 音乐目录，之后这里每天 06:00 会为你生成个性化每日推荐。
        </p>
      </div>
      <div class="flex flex-wrap items-center justify-center gap-3 pt-2">
        <RouterLink to="/search" class="btn-primary px-5 py-2.5 text-sm inline-flex items-center gap-2">
          <Search class="w-4 h-4" />
          <span>搜索歌曲</span>
        </RouterLink>
        <RouterLink to="/import" class="btn-ghost px-5 py-2.5 text-sm inline-flex items-center gap-2">
          <ListPlus class="w-4 h-4" />
          <span>导入歌单</span>
        </RouterLink>
        <button @click="triggerScan" class="btn-ghost px-5 py-2.5 text-sm inline-flex items-center gap-2">
          <FolderSync class="w-4 h-4" />
          <span>扫描音乐目录</span>
        </button>
      </div>
    </div>

    <!-- Main Daily Recommendations Hero + Tracklist -->
    <template v-else>
      <section
        class="panel hero-card p-5 md:p-7 relative overflow-hidden"
      >
        <div class="flex flex-col md:flex-row md:items-center justify-between gap-6 relative z-10">
          <div class="flex items-start sm:items-center gap-3.5 sm:gap-5 min-w-0">
            <!-- Calendar Tile -->
            <div
              class="tile-glow w-16 h-16 sm:w-20 sm:h-20 md:w-24 md:h-24 rounded-2xl shrink-0 flex flex-col items-center justify-center border"
              style="background: var(--bg-elevated); border-color: var(--border-strong)"
            >
              <span class="text-xs font-medium" style="color: var(--accent)">{{ monthLabel }}</span>
              <span class="text-2xl sm:text-3xl md:text-4xl font-bold leading-none mt-1 tabular-nums">{{ dayLabel }}</span>
            </div>

            <div class="space-y-1.5 min-w-0 flex-1">
              <h1 class="text-2xl md:text-3xl font-bold tracking-tight text-gradient">每日歌曲推荐</h1>
              <p class="text-xs md:text-sm" style="color: var(--text-secondary)">
                基于你的本地曲库 {{ data.library_tracks }} 首歌曲 · {{ data.library_artists }} 位歌手智能生成
                <span v-if="data.batch_date" class="ml-1">· {{ data.batch_date }}</span>
              </p>

              <!-- Action Bar -->
              <div class="flex flex-wrap items-center gap-2.5 pt-2">
                <button @click="playAll" class="btn-primary px-4 py-2 text-sm inline-flex items-center gap-1.5" :disabled="!data.items.length">
                  <Play class="w-4 h-4" />
                  <span>播放全部</span>
                </button>
                <button
                  v-if="!batchMode"
                  @click="enterBatchMode"
                  class="btn-ghost px-4 py-2 text-sm inline-flex items-center gap-1.5"
                  :disabled="!data.items.length"
                >
                  <Download class="w-4 h-4" />
                  <span>批量下载</span>
                </button>
                <template v-else>
                  <button
                    @click="submitBatchDownload"
                    class="btn-primary px-4 py-2 text-sm inline-flex items-center gap-1.5"
                    :disabled="selectedIds.size === 0"
                  >
                    <Download class="w-4 h-4" />
                    <span>下载已选 ({{ selectedIds.size }})</span>
                  </button>
                  <button @click="batchMode = false" class="btn-ghost px-3 py-2 text-sm">取消</button>
                </template>
                <button @click="refreshBatch" class="btn-ghost px-3.5 py-2 text-sm inline-flex items-center gap-1.5" :disabled="refreshing">
                  <RefreshCw class="w-4 h-4" :class="{ 'animate-spin': refreshing }" />
                  <span>{{ refreshing ? "生成中..." : "换一批" }}</span>
                </button>
                <button
                  v-if="data.has_previous_batch"
                  @click="loadPreviousBatch"
                  class="btn-ghost px-3 py-2 text-xs"
                >
                  上一批
                </button>
              </div>
            </div>
          </div>

          <!-- Right: 3 Stacked Covers (§5.3) -->
          <div v-if="heroCovers.length" class="hero-covers hidden lg:flex items-center -space-x-6 pr-2 shrink-0">
            <img
              v-for="(c, idx) in heroCovers"
              :key="idx"
              :src="c"
              class="w-20 h-20 rounded-xl object-cover border-2 shadow-xl"
              :style="{
                borderColor: 'var(--bg-panel)',
                transform: idx === 0 ? 'rotate(-6deg)' : idx === 2 ? 'rotate(6deg)' : 'translateY(-4px)',
                zIndex: idx === 1 ? 10 : 5,
              }"
            />
          </div>
        </div>
      </section>

      <!-- Tracklist Header + Mode Switch -->
      <div class="flex flex-wrap items-center justify-between gap-3">
        <div class="flex items-center gap-2.5">
          <h2 class="text-base font-semibold">今日推荐歌曲 ({{ data.items.length }})</h2>
          <span class="text-xs" style="color: var(--text-muted)">每天 06:00 自动更新</span>
        </div>
        <div class="flex items-center gap-1.5 p-1 rounded-xl" style="background: var(--bg-panel); border: 1px solid var(--border-subtle)">
          <button
            v-for="m in modes"
            :key="m.id"
            @click="switchMode(m.id)"
            class="px-2.5 py-1 rounded-lg text-xs font-medium transition-colors"
            :style="
              data.mode === m.id
                ? { background: 'var(--accent-soft)', color: 'var(--accent)' }
                : { color: 'var(--text-secondary)' }
            "
          >
            {{ m.label }}
          </button>
        </div>
      </div>

      <!-- Loading Skeleton -->
      <div v-if="loading" class="panel shimmer p-8 text-center text-sm" style="color: var(--text-muted)">
        正在根据你的曲库生成推荐...
      </div>

      <!-- Tracklist Rows -->
      <div v-else class="panel divide-y overflow-hidden" style="border-color: var(--border-subtle)">
        <div
          v-for="(item, idx) in data.items"
          :key="item.id"
          class="track-row px-4 py-3 flex items-center gap-3.5"
          :class="{ 'track-row--playing': isPlayingItem(item) }"
        >
          <input
            v-if="batchMode"
            type="checkbox"
            :checked="selectedIds.has(item.id)"
            :disabled="item.in_library"
            @change="toggleSelect(item.id)"
            class="w-4 h-4 accent-[#5BE1B5] shrink-0"
          />

          <!-- Cover / Playing Indicator (§5.3) -->
          <button
            @click="playSingle(item, idx)"
            class="relative w-12 h-12 rounded-xl overflow-hidden shrink-0 group flex items-center justify-center"
            style="background: var(--bg-elevated)"
            :aria-label="`试听 ${item.title}`"
          >
            <img v-if="item.cover_url" :src="item.cover_url" class="w-full h-full object-cover transition-transform duration-300 group-hover:scale-105" />
            <Music2 v-else class="w-5 h-5" style="color: var(--text-muted)" />
            <div
              class="absolute inset-0 flex items-center justify-center transition-opacity"
              :class="isPlayingItem(item) ? 'bg-black/55 opacity-100' : 'bg-black/50 opacity-0 group-hover:opacity-100'"
            >
              <Pause v-if="isPlayingItem(item) && player.playing" class="w-5 h-5" style="color: var(--accent)" />
              <Play v-else class="w-5 h-5 text-white ml-0.5" />
            </div>
          </button>

          <!-- Song Info & Verifiable Reason (§5.3: clean secondary line) -->
          <div class="min-w-0 flex-1">
            <div class="flex items-center gap-2">
              <span
                class="text-sm font-semibold truncate"
                :style="isPlayingItem(item) ? { color: 'var(--accent)' } : {}"
              >
                {{ item.title }}
              </span>
              <span v-if="isPlayingItem(item) && player.playing" class="eq" aria-hidden="true"><span /><span /><span /></span>
              <span
                v-if="item.in_library"
                class="px-1.5 py-0.5 rounded text-[10px] font-medium shrink-0"
                style="background: var(--accent-soft); color: var(--accent)"
              >
                已在库
              </span>
            </div>
            <div class="text-xs truncate mt-0.5" style="color: var(--text-secondary)">
              {{ item.artist }}<span v-if="item.album"> · {{ item.album }}</span>
            </div>
            <div class="text-[11px] truncate mt-0.5" style="color: var(--text-muted)">
              {{ item.reason }}
            </div>
          </div>

          <!-- Duration -->
          <span class="hidden sm:inline text-xs tabular-nums shrink-0" style="color: var(--text-muted)">
            {{ formatDuration(item.duration_ms) }}
          </span>

          <!-- Actions: Download + Dislike -->
          <div class="flex items-center gap-1 shrink-0">
            <button
              v-if="!item.in_library"
              @click="downloadOne(item)"
              class="p-2 rounded-lg hover:bg-white/10"
              style="color: var(--text-secondary)"
              title="下载无损/高音质"
              aria-label="下载"
            >
              <Download class="w-4 h-4" />
            </button>
            <button
              @click="dismissOne(item)"
              class="p-2 rounded-lg hover:bg-white/10"
              style="color: var(--text-muted)"
              title="不感兴趣"
              aria-label="不感兴趣"
            >
              <ThumbsDown class="w-4 h-4" />
            </button>
          </div>
        </div>
      </div>
    </template>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { RouterLink } from "vue-router";
import {
  AudioWaveform,
  Download,
  FolderSync,
  ListPlus,
  Loader2,
  Music2,
  Pause,
  Play,
  RefreshCw,
  Search,
  ThumbsDown,
} from "lucide-vue-next";
import { api, formatDuration } from "../api/client";
import { useAppStore } from "../stores/app";
import { useDownloadsStore } from "../stores/downloads";
import { usePlayerStore, type PlayableTrack } from "../stores/player";

const app = useAppStore();
const player = usePlayerStore();
const downloads = useDownloadsStore();

const loading = ref(true);
const refreshing = ref(false);
const batchMode = ref(false);
const selectedIds = ref<Set<number>>(new Set());

const data = ref<{
  batch_date: string;
  batch_no: number;
  latest_batch_no: number;
  has_previous_batch: boolean;
  mode: string;
  library_tracks: number;
  library_artists: number;
  items: any[];
}>({
  batch_date: "",
  batch_no: 0,
  latest_batch_no: 0,
  has_previous_batch: false,
  mode: "balanced",
  library_tracks: 0,
  library_artists: 0,
  items: [],
});

const modes = [
  { id: "balanced", label: "均衡推荐" },
  { id: "familiar", label: "听点熟悉的" },
  { id: "discover", label: "发现新歌" },
];

const nowDate = computed(() => {
  if (data.value.batch_date) {
    const [y, m, d] = data.value.batch_date.split("-").map(Number);
    return new Date(y, (m || 1) - 1, d || 1);
  }
  return new Date();
});

const monthLabel = computed(() => `${nowDate.value.getMonth() + 1}月`);
const dayLabel = computed(() => String(nowDate.value.getDate()).padStart(2, "0"));
const heroCovers = computed(() =>
  data.value.items
    .map((i) => i.cover_url)
    .filter(Boolean)
    .slice(0, 3)
);

function toPlayable(item: any): PlayableTrack {
  return {
    uid: `rec:${item.source}:${item.song_id}`,
    title: item.title,
    artist: item.artist,
    album: item.album,
    cover_url: item.cover_url,
    duration_ms: item.duration_ms,
    source: item.source,
    song_id: item.song_id,
  };
}

function isPlayingItem(item: any) {
  return player.currentTrack?.uid === `rec:${item.source}:${item.song_id}`;
}

function playSingle(item: any, idx: number) {
  if (isPlayingItem(item)) {
    player.togglePlay();
  } else {
    // Load the entire daily recommendation list top-to-bottom starting from clicked index
    player.playAll(data.value.items.map(toPlayable), idx);
  }
}

function playAll() {
  if (!data.value.items.length) return;
  player.playAll(data.value.items.map(toPlayable), 0);
}

function enterBatchMode() {
  selectedIds.value = new Set(data.value.items.filter((i) => !i.in_library).map((i) => i.id));
  batchMode.value = true;
}

function toggleSelect(id: number) {
  const s = new Set(selectedIds.value);
  if (s.has(id)) s.delete(id);
  else s.add(id);
  selectedIds.value = s;
}

async function downloadOne(item: any) {
  try {
    await downloads.enqueueTrack({
      source: item.source,
      song_id: item.song_id,
      title: item.title,
      artist: item.artist,
      album: item.album,
      album_id: item.album_id || "",
      cover_url: item.cover_url || "",
      duration_ms: item.duration_ms || 0,
    });
    app.notify(`已加入下载队列：《${item.title}》`, "success");
  } catch (e: any) {
    app.notify(e?.message || "加入队列失败", "error");
  }
}

async function submitBatchDownload() {
  const chosen = data.value.items.filter((i) => selectedIds.value.has(i.id));
  if (!chosen.length) return;
  try {
    const res = await api.post("/api/downloads/batch", {
      tracks: chosen.map((i) => ({
        source: i.source,
        song_id: i.song_id,
        title: i.title,
        artist: i.artist,
        album: i.album,
        cover_url: i.cover_url || "",
        duration_ms: i.duration_ms || 0,
      })),
    });
    batchMode.value = false;
    app.notify(`已提交 ${res.created} 首新下载任务`, "success");
  } catch (e: any) {
    app.notify(e?.message || "批量提交失败", "error");
  }
}

async function loadDaily(batchNo?: number) {
  loading.value = true;
  try {
    const qs = batchNo ? `?batch_no=${batchNo}` : "";
    data.value = await api.get(`/api/recommend/daily${qs}`);
  } catch (e: any) {
    app.notify(e?.message || "加载每日推荐失败", "error");
  } finally {
    loading.value = false;
  }
}

async function refreshBatch() {
  refreshing.value = true;
  try {
    const res = await api.post(`/api/recommend/refresh?mode=${data.value.mode}`);
    if (res.refresh_error) {
      app.notify(res.refresh_error, "warning");
    } else {
      data.value = res;
      app.notify("已生成新一期推荐", "success");
    }
  } catch (e: any) {
    app.notify(e?.message || "换批失败", "error");
  } finally {
    refreshing.value = false;
  }
}

async function loadPreviousBatch() {
  if (data.value.batch_no > 1) {
    await loadDaily(data.value.batch_no - 1);
  }
}

async function switchMode(m: string) {
  data.value.mode = m;
  await api.put("/api/settings", { recommend_mode: m });
  app.notify("已切换推荐偏好，下次换批生效", "info");
}

async function dismissOne(item: any) {
  try {
    await api.post(`/api/recommend/${item.id}/dismiss`);
    data.value.items = data.value.items.filter((x) => x.id !== item.id);
    app.notify(`已移除《${item.title}》`, "info", {
      label: "撤销",
      handler: async () => {
        await api.post(`/api/recommend/${item.id}/undo-dismiss`);
        await loadDaily(data.value.batch_no);
      },
    });
  } catch (e: any) {
    app.notify(e?.message || "操作失败", "error");
  }
}

async function triggerScan() {
  await api.post("/api/library/scan");
  app.notify("已开始后台扫描音乐目录", "info");
}

onMounted(() => loadDaily());
</script>
