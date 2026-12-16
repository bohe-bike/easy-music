<template>
  <div class="space-y-6">
    <!-- Top Stats & Tools Bar -->
    <div class="flex flex-wrap items-center justify-between gap-3">
      <div>
        <h1 class="text-xl font-bold">音乐库与工具</h1>
        <p class="text-xs mt-0.5" style="color: var(--text-secondary)">
          共 {{ stats.total_tracks }} 首本地曲目 · {{ stats.total_artists }} 位歌手 · 缺歌词 {{ stats.missing_lyrics }} 首
          <span v-if="stats.offline > 0" style="color: var(--danger)"> · 离线 {{ stats.offline }} 首</span>
        </p>
      </div>
      <div class="flex flex-wrap items-center gap-2">
        <button @click="triggerScan" class="btn-ghost px-3.5 py-2 text-xs inline-flex items-center gap-1.5">
          <FolderSync class="w-3.5 h-3.5" />
          <span>增量扫描目录</span>
        </button>
        <button @click="openUpgradeModal" class="btn-primary px-3.5 py-2 text-xs inline-flex items-center gap-1.5">
          <Sparkles class="w-3.5 h-3.5" />
          <span>高品质洗版</span>
        </button>
        <button @click="openLyricRepair" class="btn-ghost px-3.5 py-2 text-xs inline-flex items-center gap-1.5">
          <FileText class="w-3.5 h-3.5" />
          <span>一键歌词补全</span>
        </button>
        <label class="btn-ghost px-3.5 py-2 text-xs inline-flex items-center gap-1.5 cursor-pointer">
          <Upload class="w-3.5 h-3.5" />
          <span>导入旧版 SQMusic</span>
          <input type="file" accept=".json" class="hidden" @change="onSelectMigrateFile" />
        </label>
      </div>
    </div>

    <!-- Directory Warning if read-only / missing -->
    <div
      v-if="stats.directories?.music && !stats.directories.music.readable"
      class="panel p-4 text-sm"
      style="border-color: var(--danger); color: var(--danger)"
    >
      音乐目录不可读（{{ stats.directories.music.path }}），请检查 Docker 挂载与 PUID/PGID 权限。
    </div>

    <!-- Read-only Directory Warning: browsing/playback still work, writes are restricted -->
    <div
      v-if="stats.directories?.music && stats.directories.music.readable && !stats.directories.music.writable"
      class="panel p-4 text-sm"
      style="border-color: var(--amber); color: var(--amber)"
    >
      音乐目录为只读（{{ stats.directories.music.path }}），可浏览和播放已有曲目，但下载入库、歌词补全和洗版等写入操作将受限。
    </div>

    <!-- Migration Preview Banner -->
    <div v-if="migratePreview" class="panel p-4 flex flex-wrap items-center justify-between gap-3" style="border-color: var(--accent)">
      <div class="text-sm">
        <span class="font-semibold">旧版 SQMusic 导入预览：</span>
        历史下载记录 {{ migratePreview.download_records }} 条 · 歌单订阅 {{ migratePreview.monitors }} 个（导入后默认暂停，待确认启用）
      </div>
      <div class="flex items-center gap-2">
        <button @click="migratePreview = null" class="btn-ghost px-3 py-1.5 text-xs">取消</button>
        <button @click="commitMigrate" class="btn-primary px-3.5 py-1.5 text-xs">确认导入</button>
      </div>
    </div>

    <!-- Filter Bar -->
    <div class="flex flex-wrap items-center gap-2.5">
      <input
        v-model="q"
        @input="loadTracks(1)"
        placeholder="搜索本地歌名、歌手、专辑或路径..."
        class="flex-1 min-w-[200px] px-3.5 py-2 rounded-xl text-sm outline-none"
        style="background: var(--bg-panel); border: 1px solid var(--border-subtle); color: var(--text-primary)"
      />
      <button
        @click="
          favoritesOnly = !favoritesOnly;
          loadTracks(1);
        "
        class="px-3 py-2 rounded-xl text-xs font-medium"
        :style="
          favoritesOnly
            ? { background: 'var(--accent-soft)', color: 'var(--accent)', border: '1px solid var(--accent)' }
            : { background: 'var(--bg-panel)', color: 'var(--text-secondary)', border: '1px solid var(--border-subtle)' }
        "
      >
        仅看收藏
      </button>
      <button
        @click="
          missingLyric = !missingLyric;
          loadTracks(1);
        "
        class="px-3 py-2 rounded-xl text-xs font-medium"
        :style="
          missingLyric
            ? { background: 'var(--amber-soft)', color: 'var(--amber)', border: '1px solid var(--amber)' }
            : { background: 'var(--bg-panel)', color: 'var(--text-secondary)', border: '1px solid var(--border-subtle)' }
        "
      >
        仅看缺歌词
      </button>
      <button v-if="tracks.length" @click="playAllLocal" class="btn-ghost px-3.5 py-2 text-xs inline-flex items-center gap-1">
        <Play class="w-3.5 h-3.5" />
        <span>播放列表</span>
      </button>
    </div>

    <!-- Local Tracklist -->
    <div v-if="!tracks.length" class="panel p-10 text-center text-sm" style="color: var(--text-muted)">
      未找到符合条件的本地曲目
    </div>
    <div v-else class="panel divide-y overflow-hidden" style="border-color: var(--border-subtle)">
      <div
        v-for="(tr, idx) in tracks"
        :key="tr.id"
        class="px-4 py-3 flex items-center gap-3.5 hover:bg-white/[0.03] transition-colors"
      >
        <button
          @click="playLocal(idx)"
          class="relative w-11 h-11 rounded-xl overflow-hidden shrink-0 group flex items-center justify-center"
          style="background: var(--bg-elevated)"
        >
          <img v-if="tr.cover_url" :src="tr.cover_url" class="w-full h-full object-cover" />
          <Music2 v-else class="w-5 h-5" style="color: var(--text-muted)" />
          <div class="absolute inset-0 bg-black/50 opacity-0 group-hover:opacity-100 flex items-center justify-center">
            <Play class="w-4 h-4 text-white ml-0.5" />
          </div>
        </button>

        <div class="min-w-0 flex-1">
          <div class="flex items-center gap-2">
            <span class="text-sm font-semibold truncate">{{ tr.title }}</span>
            <span class="px-1.5 py-0.5 rounded text-[10px]" style="background: var(--bg-elevated); color: var(--text-secondary)">
              {{ (tr.audio_format || "").toUpperCase() }}
            </span>
            <span
              v-if="tr.is_offline"
              class="px-1.5 py-0.5 rounded text-[10px]"
              style="background: var(--danger); color: #fff"
            >
              离线
            </span>
            <span
              v-if="!tr.has_lyric"
              class="px-1.5 py-0.5 rounded text-[10px]"
              style="background: var(--amber-soft); color: var(--amber)"
            >
              缺歌词
            </span>
          </div>
          <div class="text-xs truncate mt-0.5" style="color: var(--text-secondary)">
            {{ tr.artist || "未知歌手" }}<span v-if="tr.album"> · {{ tr.album }}</span>
          </div>
        </div>

        <span class="hidden sm:inline text-xs tabular-nums shrink-0" style="color: var(--text-muted)">
          {{ formatDuration(tr.duration_ms) }}
        </span>

        <button @click="toggleFav(tr)" class="p-2 rounded-lg hover:bg-white/10 shrink-0" aria-label="收藏">
          <Heart class="w-4 h-4" :style="tr.is_favorite ? { color: 'var(--accent)', fill: 'var(--accent)' } : { color: 'var(--text-muted)' }" />
        </button>
      </div>
    </div>

    <!-- Quality Upgrade / 洗版 Modal (Mobile-safe z-[60] bottom sheet) -->
    <div
      v-if="upgradeModal"
      class="fixed inset-0 z-[60] flex items-end sm:items-center justify-center bg-black/70 p-0 sm:p-4"
      @click.self="upgradeModal = false"
    >
      <div
        class="panel w-full sm:max-w-2xl p-5 sm:p-6 space-y-4 max-h-[88dvh] flex flex-col rounded-b-none sm:rounded-2xl"
        style="padding-bottom: calc(1.25rem + env(safe-area-inset-bottom))"
      >
        <div class="flex items-center justify-between">
          <div>
            <h3 class="text-base font-bold">高品质替换（曲库洗版）</h3>
            <p class="text-xs mt-0.5" style="color: var(--text-secondary)">
              严格核对录音版本与时长，仅在新文件下载并校验通过无损/更高码率后才替换原文件，保留原有标签与 .lrc 歌词
            </p>
          </div>
          <button @click="upgradeModal = false" class="p-1.5 rounded-lg btn-ghost"><X class="w-4 h-4" /></button>
        </div>

        <!-- Scope & Safe Delete Options -->
        <div class="flex flex-wrap items-center justify-between gap-3">
          <div class="flex items-center gap-1.5 p-1 rounded-xl" style="background: var(--bg-app); border: 1px solid var(--border-subtle)">
            <button
              @click="changeUpgradeScope('non_lossless')"
              class="px-3 py-1 rounded-lg text-xs font-medium"
              :style="upgradeScope === 'non_lossless' ? { background: 'var(--accent-soft)', color: 'var(--accent)' } : { color: 'var(--text-secondary)' }"
            >
              全部非无损 (MP3/M4A → FLAC)
            </button>
            <button
              @click="changeUpgradeScope('low_bitrate')"
              class="px-3 py-1 rounded-lg text-xs font-medium"
              :style="upgradeScope === 'low_bitrate' ? { background: 'var(--accent-soft)', color: 'var(--accent)' } : { color: 'var(--text-secondary)' }"
            >
              仅低码率 (&lt; 280K)
            </button>
          </div>

          <label class="flex items-center gap-2 text-xs cursor-pointer" style="color: var(--text-secondary)">
            <input v-model="upgradeDeleteOld" type="checkbox" class="w-3.5 h-3.5 accent-[#5BE1B5]" />
            <span>校验通过后删除旧的低音质文件</span>
          </label>
        </div>

        <!-- Live Running / Finished Job Status -->
        <div v-if="upgradeStatus && upgradeStatus.status !== 'idle'" class="p-4 rounded-xl space-y-2.5 text-sm" style="background: var(--bg-app)">
          <div class="flex items-center justify-between">
            <span class="font-medium">
              {{
                upgradeStatus.status === "running"
                  ? `洗版中：${upgradeStatus.current_title || "准备中..."}`
                  : upgradeStatus.status === "cancelled"
                  ? "已停止洗版"
                  : "洗版完成"
              }}
              ({{ upgradeStatus.processed }} / {{ upgradeStatus.total }})
            </span>
            <button
              v-if="upgradeStatus.status === 'running'"
              @click="cancelUpgrade"
              class="btn-ghost px-2.5 py-1 text-xs"
              style="color: var(--danger)"
            >
              停止任务
            </button>
          </div>
          <div v-if="upgradeStatus.total > 0" class="w-full h-1.5 rounded-full overflow-hidden" style="background: var(--bg-panel)">
            <div
              class="h-full transition-all"
              style="background: var(--accent)"
              :style="{ width: `${Math.round((upgradeStatus.processed / upgradeStatus.total) * 100)}%` }"
            />
          </div>
          <div class="text-xs flex flex-wrap gap-3" style="color: var(--text-secondary)">
            <span style="color: var(--accent)">已升级：{{ upgradeStatus.upgraded }}</span>
            <span>无更高音质：{{ upgradeStatus.skipped_no_better }}</span>
            <span style="color: var(--amber)">版本歧义跳过：{{ upgradeStatus.skipped_ambiguous }}</span>
            <span style="color: var(--danger)">失败：{{ upgradeStatus.failed }}</span>
          </div>
          <div v-if="upgradeStatus.details?.length" class="max-h-40 overflow-y-auto divide-y text-xs pt-1">
            <div v-for="(d, i) in [...upgradeStatus.details].reverse()" :key="i" class="py-1.5 flex items-center justify-between gap-2">
              <span class="truncate font-medium">{{ d.title }}</span>
              <span
                class="shrink-0"
                :style="{
                  color: d.status === 'upgraded' ? 'var(--accent)' : d.status === 'failed' ? 'var(--danger)' : 'var(--text-muted)',
                }"
              >
                {{ d.message }}
              </span>
            </div>
          </div>
        </div>

        <!-- Preview Tracklist -->
        <div v-if="upgradePreview" class="flex-1 min-h-0 flex flex-col space-y-2">
          <div class="flex items-center justify-between text-xs" style="color: var(--text-secondary)">
            <span>发现 <b style="color: var(--accent)">{{ upgradePreview.total }}</b> 首可洗版曲目（当前已选 {{ upgradeSelectedIds.size }} 首）</span>
            <div class="flex gap-2">
              <button @click="selectAllUpgrade(true)" class="hover:underline">全选</button>
              <button @click="selectAllUpgrade(false)" class="hover:underline">全不选</button>
            </div>
          </div>
          <div class="flex-1 overflow-y-auto rounded-xl divide-y" style="background: var(--bg-app); border: 1px solid var(--border-subtle)">
            <div v-if="!upgradePreview.tracks?.length" class="p-6 text-center text-xs" style="color: var(--text-muted)">
              当前筛选范围内没有需要洗版的曲目，曲库音质已经很棒了！
            </div>
            <label
              v-for="t in upgradePreview.tracks"
              :key="t.id"
              class="px-3.5 py-2.5 flex items-center gap-3 text-xs cursor-pointer hover:bg-white/[0.03]"
            >
              <input
                type="checkbox"
                :checked="upgradeSelectedIds.has(t.id)"
                @change="toggleUpgradeSelect(t.id)"
                class="w-3.5 h-3.5 accent-[#5BE1B5] shrink-0"
              />
              <div class="min-w-0 flex-1">
                <div class="font-medium text-sm truncate">{{ t.title }}</div>
                <div class="truncate" style="color: var(--text-muted)">{{ t.artist }} · {{ t.album || "单曲" }}</div>
              </div>
              <span class="px-2 py-0.5 rounded shrink-0" style="background: var(--amber-soft); color: var(--amber)">
                {{ (t.audio_format || "").toUpperCase() }} {{ t.bitrate_kbps ? `${t.bitrate_kbps}K` : "" }}
              </span>
            </label>
          </div>
        </div>

        <div class="flex justify-end gap-2 pt-1">
          <button @click="upgradeModal = false" class="btn-ghost px-4 py-2 text-xs">关闭</button>
          <button
            @click="startUpgrade"
            class="btn-primary px-4 py-2 text-xs"
            :disabled="upgradeStatus?.status === 'running' || upgradeSelectedIds.size === 0"
          >
            开始洗版 ({{ upgradeSelectedIds.size }} 首)
          </button>
        </div>
      </div>
    </div>

    <!-- Lyric Repair Modal (Mobile-safe z-[60] bottom sheet) -->
    <div
      v-if="repairModal"
      class="fixed inset-0 z-[60] flex items-end sm:items-center justify-center bg-black/70 p-0 sm:p-4"
      @click.self="repairModal = false"
    >
      <div
        class="panel w-full sm:max-w-lg p-5 sm:p-6 space-y-4 max-h-[88dvh] overflow-y-auto rounded-b-none sm:rounded-2xl"
        style="padding-bottom: calc(1.5rem + env(safe-area-inset-bottom))"
      >
        <div class="flex items-center justify-between">
          <h3 class="text-base font-bold">歌词补全工具</h3>
          <button @click="repairModal = false" class="p-1.5 rounded-lg btn-ghost"><X class="w-4 h-4" /></button>
        </div>
        <p class="text-xs" style="color: var(--text-secondary)">
          仅写入同名 `.lrc` 文件，不修改原音频文件。默认保护所有非空歌词（含短歌词），仅补全缺失或空文件；跨源补全严格核对歌名、歌手与专辑，存在歧义时自动跳过。
        </p>

        <div v-if="repairStatus && repairStatus.status !== 'idle'" class="p-4 rounded-xl space-y-2 text-sm" style="background: var(--bg-app)">
          <div class="font-medium">
            状态：{{ repairStatus.status === "running" ? "补全中..." : "已完成" }}
            ({{ repairStatus.processed }} / {{ repairStatus.total }})
          </div>
          <div class="text-xs flex flex-wrap gap-3" style="color: var(--text-secondary)">
            <span style="color: var(--accent)">成功：{{ repairStatus.repaired }}</span>
            <span>跳过：{{ repairStatus.skipped }}</span>
            <span style="color: var(--amber)">歧义跳过：{{ repairStatus.ambiguous }}</span>
            <span style="color: var(--danger)">未找到：{{ repairStatus.failed }}</span>
          </div>
        </div>

        <div v-else-if="repairPreview" class="p-4 rounded-xl text-sm" style="background: var(--bg-app)">
          扫描到 <span class="font-bold" style="color: var(--accent)">{{ repairPreview.total }}</span> 首缺少歌词的本地曲目。
        </div>

        <div class="flex justify-end gap-2 pt-2">
          <button @click="repairModal = false" class="btn-ghost px-4 py-2 text-xs">关闭</button>
          <button
            @click="startRepair"
            class="btn-primary px-4 py-2 text-xs"
            :disabled="repairStatus?.status === 'running' || (repairPreview && repairPreview.total === 0)"
          >
            开始补全
          </button>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { onMounted, onUnmounted, ref } from "vue";
import { FileText, FolderSync, Heart, Music2, Play, Sparkles, Upload, X } from "lucide-vue-next";
import { api, formatDuration } from "../api/client";
import { useAppStore } from "../stores/app";
import { usePlayerStore, type PlayableTrack } from "../stores/player";

const app = useAppStore();
const player = usePlayerStore();

const stats = ref<any>({ total_tracks: 0, total_artists: 0, missing_lyrics: 0 });
const tracks = ref<any[]>([]);
const q = ref("");
const favoritesOnly = ref(false);
const missingLyric = ref(false);

const repairModal = ref(false);
const repairPreview = ref<any>(null);
const repairStatus = ref<any>(null);
let repairTimer: number | undefined;

const upgradeModal = ref(false);
const upgradeScope = ref<"non_lossless" | "low_bitrate">("non_lossless");
const upgradeDeleteOld = ref(false);
const upgradePreview = ref<any>(null);
const upgradeStatus = ref<any>(null);
const upgradeSelectedIds = ref<Set<number>>(new Set());
let upgradeTimer: number | undefined;

const migrateFile = ref<File | null>(null);
const migratePreview = ref<any>(null);

async function loadStats() {
  try {
    stats.value = await api.get("/api/library/stats");
  } catch {
    // ignore
  }
}

async function loadTracks(page = 1) {
  const qs = new URLSearchParams({
    page: String(page),
    page_size: "100",
    missing_lyric: String(missingLyric.value),
    favorites_only: String(favoritesOnly.value),
  });
  if (q.value.trim()) qs.set("q", q.value.trim());
  try {
    const res = await api.get(`/api/library/tracks?${qs.toString()}`);
    tracks.value = res.items || [];
  } catch {
    // ignore
  }
}

function toPlayable(tr: any): PlayableTrack {
  return {
    uid: `local:${tr.id}`,
    title: tr.title,
    artist: tr.artist,
    album: tr.album,
    cover_url: tr.cover_url ? api.withTokenQuery(tr.cover_url) : "",
    duration_ms: tr.duration_ms,
    local_id: tr.id,
    is_favorite: tr.is_favorite,
  };
}

function playLocal(index: number) {
  const clicked = tracks.value[index];
  if (clicked?.is_offline) {
    app.notify("该曲目当前处于离线状态，请检查音乐目录挂载后重新扫描", "error");
    return;
  }
  const online = tracks.value.filter((t) => !t.is_offline);
  const targetIdx = online.findIndex((t) => t.id === clicked?.id);
  if (targetIdx >= 0) {
    player.playAll(online.map(toPlayable), targetIdx);
  }
}

function playAllLocal() {
  const online = tracks.value.filter((t) => !t.is_offline);
  if (!online.length) {
    app.notify("当前列表没有可播放的在线曲目", "error");
    return;
  }
  player.playAll(online.map(toPlayable), 0);
}

async function toggleFav(tr: any) {
  const res = await api.post(`/api/library/${tr.id}/favorite`);
  tr.is_favorite = res.is_favorite;
}

async function triggerScan() {
  await api.post("/api/library/scan");
  app.notify("已开始后台增量扫描", "info");
  setTimeout(() => {
    loadStats();
    loadTracks();
  }, 2000);
}

async function openUpgradeModal() {
  upgradeModal.value = true;
  upgradeStatus.value = await api.get("/api/library/upgrade/status");
  if (upgradeStatus.value?.status === "running" && upgradeStatus.value?.job_id) {
    pollUpgrade(upgradeStatus.value.job_id);
  }
  await loadUpgradePreview();
}

async function loadUpgradePreview() {
  upgradePreview.value = await api.post("/api/library/upgrade/preview", { scope: upgradeScope.value });
  upgradeSelectedIds.value = new Set((upgradePreview.value.tracks || []).map((t: any) => t.id));
}

async function changeUpgradeScope(sc: "non_lossless" | "low_bitrate") {
  upgradeScope.value = sc;
  await loadUpgradePreview();
}

function toggleUpgradeSelect(id: number) {
  const s = new Set(upgradeSelectedIds.value);
  if (s.has(id)) s.delete(id);
  else s.add(id);
  upgradeSelectedIds.value = s;
}

function selectAllUpgrade(flag: boolean) {
  if (flag && upgradePreview.value?.tracks) {
    upgradeSelectedIds.value = new Set(upgradePreview.value.tracks.map((t: any) => t.id));
  } else {
    upgradeSelectedIds.value = new Set();
  }
}

async function startUpgrade() {
  if (upgradeSelectedIds.value.size === 0) return;
  try {
    const res = await api.post("/api/library/upgrade/start", {
      scope: upgradeScope.value,
      delete_old_file: upgradeDeleteOld.value,
      track_ids: Array.from(upgradeSelectedIds.value),
    });
    pollUpgrade(res.job_id);
  } catch (e: any) {
    app.notify(e?.message || "启动洗版失败", "error");
  }
}

async function cancelUpgrade() {
  await api.post("/api/library/upgrade/cancel");
  app.notify("正在停止洗版任务...", "info");
}

function pollUpgrade(jobId: string) {
  if (upgradeTimer) clearInterval(upgradeTimer);
  upgradeTimer = window.setInterval(async () => {
    upgradeStatus.value = await api.get(`/api/library/upgrade/status?job_id=${jobId}`);
    if (upgradeStatus.value.status !== "running") {
      clearInterval(upgradeTimer);
      await loadStats();
      await loadTracks();
      await loadUpgradePreview();
    }
  }, 1200);
}

async function openLyricRepair() {
  repairModal.value = true;
  repairStatus.value = await api.get("/api/lyric-repair/status");
  repairPreview.value = await api.post("/api/lyric-repair/preview", { overwrite_existing: false, cross_source_search: true });
}

async function startRepair() {
  try {
    const res = await api.post("/api/lyric-repair/start", { overwrite_existing: false, cross_source_search: true });
    pollRepair(res.job_id);
  } catch (e: any) {
    app.notify(e?.message || "启动失败", "error");
  }
}

function pollRepair(jobId: string) {
  if (repairTimer) clearInterval(repairTimer);
  repairTimer = window.setInterval(async () => {
    repairStatus.value = await api.get(`/api/lyric-repair/status?job_id=${jobId}`);
    if (repairStatus.value.status !== "running") {
      clearInterval(repairTimer);
      loadStats();
      loadTracks();
      api
        .post("/api/lyric-repair/preview", { overwrite_existing: false, cross_source_search: true })
        .then((res) => {
          repairPreview.value = res;
        })
        .catch(() => {});
    }
  }, 1000);
}

async function onSelectMigrateFile(e: Event) {
  const input = e.target as HTMLInputElement;
  const f = input.files?.[0];
  if (!f) return;
  migrateFile.value = f;
  const fd = new FormData();
  fd.append("file", f);
  try {
    migratePreview.value = await api.post("/api/migrate/preview", fd);
  } catch (err: any) {
    app.notify(err?.message || "解析导出文件失败", "error");
  }
}

async function commitMigrate() {
  if (!migrateFile.value) return;
  const fd = new FormData();
  fd.append("file", migrateFile.value);
  try {
    const res = await api.post("/api/migrate/commit", fd);
    migratePreview.value = null;
    app.notify(`迁移完成：关联 ${res.linked_tracks} 首曲目，导入 ${res.imported_monitors} 个订阅`, "success");
  } catch (err: any) {
    app.notify(err?.message || "导入失败", "error");
  }
}

onMounted(() => {
  loadStats();
  loadTracks();
});

onUnmounted(() => {
  if (repairTimer) clearInterval(repairTimer);
  if (upgradeTimer) clearInterval(upgradeTimer);
});
</script>
