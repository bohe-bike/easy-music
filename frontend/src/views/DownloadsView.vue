<template>
  <div class="space-y-5">
    <!-- Header & Live Speed -->
    <div class="flex flex-wrap items-center justify-between gap-3">
      <div>
        <h1 class="text-xl font-bold text-gradient">下载中心</h1>
        <p class="text-xs mt-0.5" style="color: var(--text-secondary)">
          实时任务队列 · 原子写入与自动标签校验 · 清理历史不会删除音频文件
        </p>
      </div>
      <div class="flex flex-wrap items-center gap-2">
        <span
          v-if="downloads.totalSpeedBps > 0"
          class="px-3 py-1.5 rounded-xl text-xs font-semibold"
          style="background: var(--accent-soft); color: var(--accent)"
        >
          ↓ {{ formatBytes(downloads.totalSpeedBps) }}/s
        </span>
        <button @click="retryAllFailed" class="btn-ghost px-3 py-1.5 text-xs">重试全部失败</button>
        <button
          v-if="noLyricCount > 0"
          @click="acceptAllNoLyric"
          class="btn-ghost px-3 py-1.5 text-xs"
          style="color: var(--amber); border-color: var(--amber)"
        >
          忽略全部缺歌词 ({{ noLyricCount }})
        </button>
        <button v-if="failedCount > 0" @click="clearFailed" class="btn-ghost px-3 py-1.5 text-xs" style="color: var(--danger)">
          清理失败记录
        </button>
        <button @click="clearCompleted" class="btn-ghost px-3 py-1.5 text-xs">清理已完成记录</button>
      </div>
    </div>

    <!-- Status Tabs + Filters (§5.3) -->
    <div class="flex flex-wrap items-center justify-between gap-3">
      <div class="flex items-center gap-1.5 p-1 rounded-xl" style="background: var(--bg-panel); border: 1px solid var(--border-subtle)">
        <button
          v-for="t in statusTabs"
          :key="t.id"
          @click="activeStatus = t.id"
          class="px-3 py-1.5 rounded-lg text-xs font-medium"
          :style="
            activeStatus === t.id
              ? { background: 'var(--accent-soft)', color: 'var(--accent)' }
              : { color: 'var(--text-secondary)' }
          "
        >
          {{ t.label }} ({{ countByTab(t.id) }})
        </button>
      </div>

      <div class="flex items-center gap-2">
        <select
          v-model="sourceFilter"
          class="px-3 py-1.5 rounded-xl text-xs outline-none"
          style="background: var(--bg-panel); border: 1px solid var(--border-subtle); color: var(--text-primary)"
        >
          <option value="all">全部音源</option>
          <option value="kw">酷我</option>
          <option value="netease">网易云</option>
          <option value="qqvip">QQ音乐</option>
          <option value="kg">酷狗</option>
          <option value="ytmusic">YouTube Music</option>
        </select>
        <input
          v-model="keyword"
          placeholder="筛选歌名/歌手/专辑..."
          class="em-input px-3 py-1.5 rounded-xl text-xs outline-none w-44"
          style="background: var(--bg-panel); border: 1px solid var(--border-subtle); color: var(--text-primary)"
        />
      </div>
    </div>

    <!-- Task List -->
    <div v-if="!filteredTasks.length" class="panel p-10 text-center text-sm" style="color: var(--text-muted)">
      当前筛选下暂无下载任务
    </div>

    <div v-else class="panel divide-y overflow-hidden">
      <div v-for="t in filteredTasks" :key="t.id" class="p-3.5 sm:p-4 space-y-2.5">
        <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-2.5 sm:gap-3">
          <div class="flex items-center gap-3 min-w-0 flex-1">
            <img v-if="t.cover_url" :src="t.cover_url" class="w-11 h-11 rounded-xl object-cover shrink-0" />
            <div v-else class="w-11 h-11 rounded-xl flex items-center justify-center shrink-0" style="background: var(--bg-elevated)">
              <Music2 class="w-5 h-5" style="color: var(--text-muted)" />
            </div>
            <div class="min-w-0 flex-1">
              <div class="flex items-center gap-2 flex-wrap">
                <span class="text-sm font-semibold truncate">{{ t.title }}</span>
                <span class="px-1.5 py-0.5 rounded text-[10px] font-medium" style="background: var(--bg-elevated); color: var(--text-secondary)">
                  {{ (t.actual_format || t.quality).toUpperCase() }}
                </span>
                <span
                  v-if="t.origin_source && t.origin_source !== (t.resolved_source || t.source)"
                  class="px-1.5 py-0.5 rounded text-[10px]"
                  style="background: var(--bg-elevated); color: var(--text-muted)"
                  :title="`原清单来源：${sourceLabel(t.origin_source)} (${t.origin_song_id})`"
                >
                  来自 {{ sourceLabel(t.origin_source) }}
                </span>
                <span
                  v-if="t.resolved_source && t.resolved_source !== t.source"
                  class="px-1.5 py-0.5 rounded text-[10px]"
                  style="background: var(--accent-soft); color: var(--accent)"
                >
                  跨源 · {{ sourceLabel(t.resolved_source) }}
                </span>
              </div>
              <div class="text-xs truncate mt-0.5" style="color: var(--text-secondary)">
                {{ t.artist }}<span v-if="t.album"> · {{ t.album }}</span>
              </div>
            </div>
          </div>

          <!-- Stage / Status & Actions (wraps cleanly on mobile) -->
          <div class="flex flex-wrap items-center gap-1.5 sm:gap-2 shrink-0">
            <span class="text-xs font-medium" :style="statusColor(t.status)">
              <template v-if="t.status === 'downloading'">
                下载中 {{ t.progress }}% · {{ formatBytes(t.speed_bps) }}/s
              </template>
              <template v-else-if="t.status === 'completed'">
                已完成 · {{ formatBytes(t.file_size) }}
              </template>
              <template v-else>
                {{ t.stage }}
              </template>
            </span>

            <button
              v-if="t.status === 'downloading' || t.status === 'waiting'"
              @click="pause(t.id)"
              class="btn-ghost px-2.5 py-1 text-xs"
            >
              暂停
            </button>
            <button
              v-if="t.status === 'paused' || t.status === 'failed'"
              @click="retry(t.id)"
              class="btn-ghost px-2.5 py-1 text-xs"
            >
              重试
            </button>
            <button
              v-if="t.status === 'failed' || t.status === 'needs_review'"
              @click="openFulfillUrl(t)"
              class="btn-ghost px-2.5 py-1 text-xs"
              style="color: var(--accent); border-color: var(--accent)"
              title="粘贴 B站 / YouTube / SoundCloud 链接提取音频补齐"
            >
              从链接补充
            </button>
            <label
              v-if="t.status === 'failed' || t.status === 'needs_review'"
              class="btn-ghost px-2.5 py-1 text-xs cursor-pointer"
              title="上传本地音频文件并自动写入本曲标签与封面"
            >
              上传音频
              <input type="file" accept="audio/*,.flac,.mp3,.m4a,.wav,.ogg" class="hidden" @change="(e) => onUploadFulfill(t, e)" />
            </label>
            <button
              v-if="(t.status === 'failed' || t.status === 'needs_review') && t.source !== 'kw'"
              @click="retry(t.id, 'kw')"
              class="btn-primary px-2.5 py-1 text-xs"
            >
              换酷我重试
            </button>
            <button
              v-if="t.status === 'completed_no_lyric'"
              @click="retryLyric(t.id)"
              class="btn-ghost px-2.5 py-1 text-xs"
              style="color: var(--amber); border-color: var(--amber)"
            >
              仅补歌词
            </button>
            <button
              v-if="t.status === 'completed_no_lyric'"
              @click="acceptNoLyric(t.id)"
              class="btn-ghost px-2.5 py-1 text-xs"
              title="纯音乐或暂无歌词时，直接标为已完成移出需处理"
            >
              忽略
            </button>
            <button @click="removeRecord(t.id)" class="p-1.5 rounded-lg hover:bg-white/10" style="color: var(--text-muted)" title="移除记录">
              <Trash2 class="w-3.5 h-3.5" />
            </button>
          </div>
        </div>

        <!-- Byte Progress Bar ONLY during active transfer (§5.3) -->
        <div v-if="t.status === 'downloading'" class="w-full h-1.5 rounded-full overflow-hidden" style="background: var(--bg-app)">
          <div class="em-progress-fill h-full transition-all duration-300 rounded-full" :style="{ width: `${t.progress}%` }" />
        </div>

        <!-- Inline Needs-Review Version Confirm -->
        <div v-if="t.status === 'needs_review' && t.candidates?.length" class="p-3 rounded-xl space-y-2" style="background: var(--bg-app)">
          <div class="text-xs font-medium" style="color: var(--amber)">{{ t.message }}</div>
          <div class="flex flex-wrap gap-2">
            <button
              v-for="(c, idx) in t.candidates.slice(0, 3)"
              :key="idx"
              @click="confirmCandidate(t.id, idx)"
              class="btn-ghost px-3 py-1.5 text-xs"
            >
              选用：{{ c.version_tag }} · {{ sourceLabel(c.track.source) }} {{ c.chosen_quality.toUpperCase() }} ({{ formatDuration(c.track.duration_ms) }})
            </button>
          </div>
        </div>

        <div v-else-if="t.message" class="text-xs" style="color: var(--text-muted)">
          {{ t.message }}
        </div>
      </div>
    </div>

    <!-- Fulfill from Custom URL Modal (Mobile-safe z-[60] bottom sheet / desktop center) -->
    <div
      v-if="fulfillModal.open"
      class="em-modal-backdrop fixed inset-0 z-[60] flex items-end sm:items-center justify-center bg-black/70 p-0 sm:p-4"
      @click.self="fulfillModal.open = false"
    >
      <div
        class="em-modal-card panel w-full sm:max-w-md p-5 sm:p-6 space-y-4 rounded-b-none sm:rounded-2xl max-h-[88dvh] overflow-y-auto"
        style="padding-bottom: calc(1.5rem + env(safe-area-inset-bottom))"
      >
        <div>
          <h3 class="text-base font-bold">从链接提取音频补充入库</h3>
          <p class="text-xs mt-1" style="color: var(--text-secondary)">
            目标曲目：<b>{{ fulfillModal.task?.title }}</b> - {{ fulfillModal.task?.artist }}
          </p>
          <p class="text-xs mt-0.5" style="color: var(--text-muted)">
            支持粘贴 B 站（bilibili）、YouTube 普通视频、SoundCloud 链接，自动提取纯音频并写入本曲标签与封面。
          </p>
        </div>
        <input
          v-model="fulfillModal.url"
          placeholder="https://www.bilibili.com/video/BV... 或 YouTube / SoundCloud 链接"
          class="w-full px-3.5 py-2.5 rounded-xl text-sm outline-none"
          style="background: var(--bg-app); border: 1px solid var(--border-subtle); color: var(--text-primary)"
          :disabled="fulfillModal.loading"
        />
        <!-- Live extraction & download progress -->
        <div
          v-if="fulfillModal.loading"
          class="p-3 rounded-xl space-y-2"
          style="background: var(--bg-app); border: 1px solid var(--border-subtle)"
        >
          <div class="flex items-center justify-between text-xs gap-2">
            <span class="font-medium truncate" style="color: var(--accent)">
              {{ liveFulfillTask?.stage || "正在解析链接音频流..." }}
            </span>
            <span class="tabular-nums shrink-0" style="color: var(--text-secondary)">
              <template v-if="liveFulfillTask?.progress > 0">
                {{ liveFulfillTask.progress }}%
                <template v-if="liveFulfillTask.speed_bps"> · {{ formatBytes(liveFulfillTask.speed_bps) }}/s</template>
              </template>
              <template v-else>解析中...</template>
            </span>
          </div>
          <div class="h-1.5 w-full rounded-full overflow-hidden" style="background: var(--bg-elevated)">
            <div
              v-if="liveFulfillTask?.progress > 0"
              class="h-full rounded-full transition-all duration-300"
              :style="{ width: `${liveFulfillTask.progress}%`, background: 'var(--accent)' }"
            />
            <div
              v-else
              class="h-full w-1/3 rounded-full animate-pulse"
              style="background: var(--accent)"
            />
          </div>
          <div class="flex items-center justify-between text-[11px]" style="color: var(--text-muted)">
            <span>解析 YouTube / B站 音频流通常需 3–15 秒</span>
            <span v-if="liveFulfillTask?.total_bytes" class="tabular-nums">
              {{ formatBytes(liveFulfillTask.downloaded_bytes || 0) }} / {{ formatBytes(liveFulfillTask.total_bytes) }}
            </span>
          </div>
        </div>
        <div class="flex justify-end gap-2">
          <button @click="fulfillModal.open = false" class="btn-ghost px-4 py-2 text-xs">
            {{ fulfillModal.loading ? "后台继续" : "取消" }}
          </button>
          <button
            @click="submitFulfillUrl()"
            class="btn-primary px-4 py-2 text-xs"
            :disabled="fulfillModal.loading || !fulfillModal.url.trim()"
          >
            {{ fulfillModal.loading ? "提取下载中..." : "开始提取入库" }}
          </button>
        </div>
      </div>
    </div>

    <!-- Manual Supplement Duration Mismatch Confirmation (P1-01) -->
    <div
      v-if="durationConfirm.open"
      class="em-modal-backdrop fixed inset-0 z-[70] flex items-end sm:items-center justify-center bg-black/70 p-0 sm:p-4"
      @click.self="durationConfirm.open = false"
    >
      <div
        class="em-modal-card panel w-full sm:max-w-md p-5 sm:p-6 space-y-4 rounded-b-none sm:rounded-2xl max-h-[88dvh] overflow-y-auto"
        style="padding-bottom: calc(1.5rem + env(safe-area-inset-bottom))"
      >
        <div>
          <h3 class="text-base font-bold">音频时长与原曲差异较大</h3>
          <p class="text-xs mt-1" style="color: var(--text-secondary)">
            目标曲目：<b>{{ durationConfirm.task?.title }}</b> - {{ durationConfirm.task?.artist }}
          </p>
        </div>
        <div class="grid grid-cols-2 gap-3 text-sm">
          <div class="p-3 rounded-xl" style="background: var(--bg-app)">
            <div class="text-[11px]" style="color: var(--text-muted)">原曲时长</div>
            <div class="font-semibold mt-0.5">{{ formatDuration(durationConfirm.expected) }}</div>
          </div>
          <div class="p-3 rounded-xl" style="background: var(--bg-app)">
            <div class="text-[11px]" style="color: var(--text-muted)">文件实际时长</div>
            <div class="font-semibold mt-0.5" style="color: var(--amber)">{{ formatDuration(durationConfirm.actual) }}</div>
          </div>
        </div>
        <p class="text-xs" style="color: var(--text-secondary)">
          两者时长差异超出自动校验容差，请确认这是同一录音的版本。确认后仍会按手动补档写入曲库。
        </p>
        <div class="flex justify-end gap-2">
          <button
            @click="durationConfirm.open = false"
            class="btn-ghost px-4 py-2 text-xs"
            :disabled="durationConfirm.loading"
          >
            取消
          </button>
          <button
            @click="confirmDurationMismatch"
            class="btn-primary px-4 py-2 text-xs"
            :disabled="durationConfirm.loading"
          >
            {{ durationConfirm.loading ? "入库中..." : "确认仍然入库" }}
          </button>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { useRoute } from "vue-router";
import { Music2, Trash2 } from "lucide-vue-next";
import { api, formatBytes, formatDuration } from "../api/client";
import { useAppStore } from "../stores/app";
import { useDownloadsStore } from "../stores/downloads";

const route = useRoute();
const app = useAppStore();
const downloads = useDownloadsStore();

const activeStatus = ref<string>(String(route.query.status || "all"));
const sourceFilter = ref<string>(String(route.query.source || "all"));
const keyword = ref("");
const fulfillModal = ref<{ open: boolean; task: any; url: string; loading: boolean }>({
  open: false,
  task: null,
  url: "",
  loading: false,
});
const durationConfirm = ref<{
  open: boolean;
  task: any;
  expected: number;
  actual: number;
  mode: "url" | "upload";
  url: string;
  file: File | null;
  loading: boolean;
}>({
  open: false,
  task: null,
  expected: 0,
  actual: 0,
  mode: "url",
  url: "",
  file: null,
  loading: false,
});

const noLyricCount = computed(() => downloads.items.filter((t) => t.status === "completed_no_lyric").length);
const failedCount = computed(() => downloads.items.filter((t) => t.status === "failed").length);
const liveFulfillTask = computed(
  () => downloads.items.find((t) => t.id === fulfillModal.value.task?.id) || fulfillModal.value.task
);

const statusTabs = [
  { id: "all", label: "全部" },
  { id: "active", label: "进行中" },
  { id: "attention", label: "需处理" },
  { id: "done", label: "已完成" },
];

function matchesTab(status: string, tab: string) {
  if (tab === "all") return true;
  if (tab === "active") return ["waiting", "downloading", "tagging", "paused"].includes(status);
  if (tab === "attention") return ["failed", "needs_review", "completed_no_lyric"].includes(status);
  if (tab === "done") return ["completed", "completed_no_lyric"].includes(status);
  return status === tab;
}

function countByTab(tab: string) {
  return downloads.items.filter((t) => matchesTab(t.status, tab)).length;
}

const filteredTasks = computed(() =>
  downloads.items.filter((t) => {
    if (!matchesTab(t.status, activeStatus.value)) return false;
    if (sourceFilter.value !== "all" && t.source !== sourceFilter.value) return false;
    if (keyword.value.trim()) {
      const kw = keyword.value.toLowerCase().trim();
      if (!t.title.toLowerCase().includes(kw) && !t.artist.toLowerCase().includes(kw) && !t.album.toLowerCase().includes(kw)) {
        return false;
      }
    }
    return true;
  })
);

function sourceLabel(s: string) {
  return ({ kw: "酷我", netease: "网易云", qqvip: "QQ音乐", kg: "酷狗", ytmusic: "YouTube Music" } as Record<string, string>)[s] || s;
}

function statusColor(st: string) {
  if (st === "completed") return { color: "var(--accent)" };
  if (st === "failed") return { color: "var(--danger)" };
  if (st === "needs_review" || st === "completed_no_lyric") return { color: "var(--amber)" };
  return { color: "var(--text-secondary)" };
}

async function pause(id: number) {
  await api.post(`/api/downloads/${id}/pause`);
}
async function retry(id: number, source?: string) {
  const qs = source ? `?source=${source}` : "";
  await api.post(`/api/downloads/${id}/retry${qs}`);
}
async function retryLyric(id: number) {
  const res = await api.post(`/api/downloads/${id}/retry-lyric`);
  app.notify(res.message || "已尝试补全歌词", res.status === "completed" ? "success" : "warning");
}
async function acceptNoLyric(id: number) {
  await api.post(`/api/downloads/${id}/accept-no-lyric`);
  await downloads.fetchSnapshot();
  app.notify("已标为已完成", "info");
}
async function acceptAllNoLyric() {
  const res = await api.post("/api/downloads/accept-all-no-lyric");
  await downloads.fetchSnapshot();
  app.notify(`已将 ${res.updated} 首缺歌词曲目标记为已完成`, "success");
}
async function clearFailed() {
  await api.post("/api/downloads/clear?scope=failed");
  await downloads.fetchSnapshot();
  app.notify("已清理失败记录", "info");
}
function openFulfillUrl(task: any) {
  fulfillModal.value = { open: true, task, url: "", loading: false };
}
function getDurationMismatch(err: any) {
  const detail = err?.detail;
  if (err?.status === 409 && detail && detail.code === "duration_mismatch") return detail;
  return null;
}
function openDurationConfirm(
  task: any,
  detail: any,
  mode: "url" | "upload",
  url = "",
  file: File | null = null
) {
  durationConfirm.value = {
    open: true,
    task,
    expected: Number(detail.expected_duration_ms || 0),
    actual: Number(detail.actual_duration_ms || 0),
    mode,
    url,
    file,
    loading: false,
  };
}
async function submitFulfillUrl(confirm = false) {
  if (!fulfillModal.value.task || !fulfillModal.value.url.trim()) return;
  fulfillModal.value.loading = true;
  try {
    const res = await api.post(
      `/api/downloads/${fulfillModal.value.task.id}/fulfill-url${confirm ? "?confirm_duration=true" : ""}`,
      { url: fulfillModal.value.url.trim() }
    );
    fulfillModal.value.open = false;
    await downloads.fetchSnapshot();
    if (res?.status === "paused") {
      app.notify(`《${fulfillModal.value.task.title}》提取已暂停`, "info");
    } else if (res?.status === "completed") {
      app.notify(`《${fulfillModal.value.task.title}》已从链接提取并入库！`, "success");
    } else {
      app.notify(res?.stage || "处理已更新", "info");
    }
  } catch (e: any) {
    const mismatch = getDurationMismatch(e);
    if (mismatch) {
      const task = fulfillModal.value.task;
      const url = fulfillModal.value.url.trim();
      fulfillModal.value.open = false;
      openDurationConfirm(task, mismatch, "url", url);
    } else {
      app.notify(e?.message || "提取失败", "error");
    }
  } finally {
    fulfillModal.value.loading = false;
  }
}
async function sendUploadFulfill(task: any, file: File) {
  const fd = new FormData();
  fd.append("file", file);
  try {
    await api.post(`/api/downloads/${task.id}/fulfill-upload`, fd);
    await downloads.fetchSnapshot();
    app.notify(`《${task.title}》已手动上传并入库！`, "success");
  } catch (err: any) {
    const mismatch = getDurationMismatch(err);
    if (mismatch) {
      openDurationConfirm(task, mismatch, "upload", "", file);
    } else {
      app.notify(err?.message || "上传失败", "error");
    }
  }
}
async function onUploadFulfill(task: any, e: Event) {
  const input = e.target as HTMLInputElement;
  const f = input.files?.[0];
  input.value = "";
  if (!f) return;
  await sendUploadFulfill(task, f);
}
async function confirmDurationMismatch() {
  const c = durationConfirm.value;
  if (!c.task || c.loading) return;
  c.loading = true;
  try {
    if (c.mode === "url") {
      await api.post(`/api/downloads/${c.task.id}/fulfill-url?confirm_duration=true`, { url: c.url });
    } else if (c.file) {
      const fd = new FormData();
      fd.append("file", c.file);
      await api.post(`/api/downloads/${c.task.id}/fulfill-upload?confirm_duration=true`, fd);
    } else {
      return;
    }
    durationConfirm.value.open = false;
    await downloads.fetchSnapshot();
    app.notify(`《${c.task.title}》已确认时长并入库！`, "success");
  } catch (err: any) {
    const mismatch = getDurationMismatch(err);
    if (mismatch) {
      c.expected = Number(mismatch.expected_duration_ms || c.expected);
      c.actual = Number(mismatch.actual_duration_ms || c.actual);
    } else {
      app.notify(err?.message || "入库失败", "error");
    }
  } finally {
    c.loading = false;
  }
}
async function confirmCandidate(id: number, idx: number) {
  await api.post(`/api/downloads/${id}/confirm-candidate?candidate_index=${idx}`);
  app.notify("已确认版本并重新入队", "success");
}
async function removeRecord(id: number) {
  await api.del(`/api/downloads/${id}`);
  downloads.items = downloads.items.filter((x) => x.id !== id);
}
async function retryAllFailed() {
  const res = await api.post("/api/downloads/retry-all-failed");
  await downloads.fetchSnapshot();
  app.notify(`已重新排队 ${res.retried} 个失败任务`, "info");
}
async function clearCompleted() {
  await api.post("/api/downloads/clear?scope=completed");
  await downloads.fetchSnapshot();
  app.notify("已清理已完成记录（本地音频文件不受影响）", "info");
}

onMounted(() => downloads.fetchSnapshot());
</script>
