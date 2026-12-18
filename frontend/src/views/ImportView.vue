<template>
  <div class="space-y-6">
    <!-- Mode Tabs: Link Parse / Text Batch / Subscriptions -->
    <div class="flex flex-wrap items-center gap-2">
      <button
        v-for="t in tabs"
        :key="t.id"
        @click="activeTab = t.id"
        class="px-4 py-2 rounded-xl text-sm font-medium transition-colors"
        :style="
          activeTab === t.id
            ? { background: 'var(--accent-soft)', color: 'var(--accent)', border: '1px solid var(--accent)' }
            : { background: 'var(--bg-panel)', color: 'var(--text-secondary)', border: '1px solid var(--border-subtle)' }
        "
      >
        {{ t.label }}
      </button>
    </div>

    <!-- URL Input -->
    <div v-if="activeTab === 'url'" class="panel p-5 space-y-3">
      <div class="text-sm font-semibold">粘贴歌单或专辑链接</div>
      <p class="text-xs" style="color: var(--text-secondary)">
        支持酷我、网易云、QQ 音乐、Spotify、YouTube Music 歌单与专辑链接。解析后先生成预览，自动识别曲库已有项与版本差异，确认后再入队下载。
      </p>
      <div class="flex flex-col sm:flex-row gap-2.5">
        <input
          v-model="urlInput"
          placeholder="粘贴网易云 / QQ / 酷我 / Spotify / YouTube Music 歌单或专辑链接"
          class="em-input flex-1 px-4 py-2.5 rounded-xl text-sm outline-none"
          style="background: var(--bg-app); border: 1px solid var(--border-subtle); color: var(--text-primary)"
        />
        <select
          v-model="quality"
          class="em-input px-3 py-2.5 rounded-xl text-sm outline-none"
          style="background: var(--bg-app); border: 1px solid var(--border-subtle); color: var(--text-primary)"
        >
          <option value="">继承默认音质</option>
          <option value="auto">最高可用音质</option>
          <option value="flac">指定 FLAC 无损</option>
          <option value="320k">指定 320K 音频</option>
        </select>
        <button @click="parseUrl" class="btn-primary px-5 py-2.5 text-sm shrink-0" :disabled="parsing || !urlInput.trim()">
          {{ parsing ? "解析中..." : "解析预览" }}
        </button>
      </div>
    </div>

    <!-- Text Batch Input -->
    <div v-if="activeTab === 'text'" class="panel p-5 space-y-3">
      <div class="text-sm font-semibold">文本批量导入</div>
      <p class="text-xs" style="color: var(--text-secondary)">每行一首，推荐格式「歌名 - 歌手」</p>
      <textarea
        v-model="textInput"
        rows="5"
        placeholder="晴天 - 周杰伦&#10;七里香 - 周杰伦&#10;富士山下 - 陈奕迅"
        class="em-input w-full p-3.5 rounded-xl text-sm outline-none"
        style="background: var(--bg-app); border: 1px solid var(--border-subtle); color: var(--text-primary)"
      />
      <div class="flex justify-end">
        <button @click="parseText" class="btn-primary px-5 py-2.5 text-sm" :disabled="parsing || !textInput.trim()">
          {{ parsing ? "匹配中..." : "匹配并预览" }}
        </button>
      </div>
    </div>

    <!-- Preview Workspace + Side-by-side VersionPicker (§5.4 matching ui_import_preview.png) -->
    <div v-if="batch && activeTab !== 'monitors'" class="grid grid-cols-1 lg:grid-cols-12 gap-5 items-start">
      <div :class="activeReviewItem ? 'lg:col-span-7' : 'lg:col-span-12'" class="space-y-4">
        <!-- Playlist Header -->
        <div class="panel p-4 flex flex-wrap items-center justify-between gap-4">
          <div class="flex items-center gap-3.5">
            <img v-if="batch.cover_url" :src="batch.cover_url" class="w-14 h-14 rounded-xl object-cover" />
            <div v-else class="w-14 h-14 rounded-xl flex items-center justify-center" style="background: var(--bg-elevated)">
              <ListMusic class="w-6 h-6" style="color: var(--accent)" />
            </div>
            <div>
              <div class="text-xs" style="color: var(--accent)">{{ batch.kind === "url" ? "歌单导入" : "文本导入" }}</div>
              <h2 class="text-lg font-bold">{{ batch.name }}</h2>
              <div class="text-xs flex flex-wrap items-center gap-2" style="color: var(--text-secondary)">
                <span>
                  <template v-if="batch.expected_total && batch.expected_total > batch.counts.all">
                    已获取 {{ batch.counts.all }} / {{ batch.expected_total }} 首
                  </template>
                  <template v-else>共 {{ batch.counts.all }} 首</template>
                </span>
                <span
                  v-if="batch.is_complete === false"
                  class="px-1.5 py-0.5 rounded text-[11px]"
                  style="background: var(--amber-soft); color: var(--amber)"
                >
                  清单不完整：{{ batch.incomplete_reason || "暂无法建立订阅基准" }}
                </span>
              </div>
            </div>
          </div>

          <div v-if="batch.kind === 'url' && batch.origin_url" class="flex items-center gap-2">
            <button
              @click="saveAsMonitor('future_only')"
              class="btn-ghost px-3 py-2 text-xs inline-flex items-center gap-1.5"
              title="仅建立基准，今后只下载歌单新加的歌曲"
            >
              <Rss class="w-3.5 h-3.5" />
              <span>订阅（仅同步新增）</span>
            </button>
            <button
              v-if="checkedIds.size > 0"
              @click="saveAsMonitor('import_selected')"
              class="btn-ghost px-3 py-2 text-xs inline-flex items-center gap-1.5"
              style="border-color: var(--accent); color: var(--accent)"
            >
              <span>订阅并导入已选 ({{ checkedIds.size }})</span>
            </button>
          </div>
        </div>

        <!-- Mutually Exclusive 4-State Filter Tabs -->
        <div class="flex flex-wrap items-center gap-4 border-b pb-2 text-sm" style="border-color: var(--border-subtle)">
          <button
            v-for="f in filterTabs"
            :key="f.id"
            @click="filterState = f.id"
            class="pb-1.5 font-medium transition-colors border-b-2"
            :style="
              filterState === f.id
                ? { color: 'var(--accent)', borderColor: 'var(--accent)' }
                : { color: 'var(--text-secondary)', borderColor: 'transparent' }
            "
          >
            {{ f.label }} {{ batch.counts[f.id] ?? 0 }}
          </button>
        </div>

        <!-- Preview Track Rows -->
        <div class="panel divide-y overflow-hidden" style="border-color: var(--border-subtle)">
          <div
            v-for="item in filteredItems"
            :key="item.id"
            @click="
              if (item.state === 'needs_review' || item.state === 'unmatched') activeReviewItem = item;
            "
            class="px-4 py-3 flex items-center gap-3 transition-colors"
            :class="item.state === 'needs_review' || item.state === 'unmatched' ? 'cursor-pointer hover:bg-white/[0.04]' : ''"
            :style="activeReviewItem?.id === item.id ? { background: 'var(--bg-panel-hover)' } : {}"
          >
            <input
              type="checkbox"
              :checked="checkedIds.has(item.id)"
              :disabled="item.state !== 'ready'"
              @click.stop
              @change="toggleChecked(item.id)"
              class="w-4 h-4 accent-[#5BE1B5] shrink-0"
            />

            <div class="min-w-0 flex-1">
              <div class="text-sm font-medium truncate">{{ item.orig_title }}</div>
              <div class="text-xs truncate" style="color: var(--text-secondary)">
                {{ item.orig_artist || "未知歌手" }}<span v-if="item.orig_album"> · {{ item.orig_album }}</span>
              </div>
            </div>

            <span class="hidden sm:inline text-xs tabular-nums shrink-0" style="color: var(--text-muted)">
              {{ formatDuration(item.orig_duration_ms) }}
            </span>

            <span
              class="text-xs font-medium shrink-0 px-2 py-0.5 rounded-md"
              :style="stateStyle(item.state)"
            >
              {{ stateLabel(item.state) }}
            </span>
          </div>
        </div>

        <!-- Bottom Submit Bar -->
        <div class="flex items-center justify-between pt-1">
          <span class="text-xs" style="color: var(--text-secondary)">
            已选 {{ checkedIds.size }} 首，共 {{ batch.counts.all }} 首
          </span>
          <button
            @click="submitSelected"
            class="btn-primary px-5 py-2.5 text-sm"
            :disabled="checkedIds.size === 0 || submitting"
          >
            {{ submitting ? "提交中..." : `加入下载队列 (${checkedIds.size})` }}
          </button>
        </div>
      </div>

      <!-- Desktop Side-by-Side / Mobile Bottom Sheet VersionPicker (§5.4) -->
      <div
        v-if="activeReviewItem"
        class="fixed inset-0 z-[60] flex items-end bg-black/70 lg:static lg:z-auto lg:block lg:bg-transparent lg:col-span-5 lg:sticky lg:top-20"
        @click.self="activeReviewItem = null"
      >
        <div
          class="w-full max-h-[86dvh] overflow-y-auto lg:max-h-none lg:overflow-visible"
          style="padding-bottom: env(safe-area-inset-bottom)"
        >
          <VersionPicker
            :item="activeReviewItem"
            @confirm="onConfirmVersion"
            @defer="onDeferVersion"
            @research="onResearchItem"
            @close="activeReviewItem = null"
          />
        </div>
      </div>
    </div>

    <!-- Playlist Subscriptions Tab -->
    <div v-if="activeTab === 'monitors'" class="space-y-4">
      <div v-if="!monitors.length" class="panel p-8 text-center text-sm" style="color: var(--text-muted)">
        暂无歌单订阅。在「歌单链接解析」中解析任意歌单后点击「保存为订阅」，即可定时自动同步新增歌曲。
      </div>
      <div v-else class="grid grid-cols-1 md:grid-cols-2 gap-4">
        <div v-for="m in monitors" :key="m.id" class="panel p-4 space-y-3">
          <div class="flex items-start justify-between gap-2">
            <div class="min-w-0">
              <div class="font-semibold text-sm truncate">{{ m.name }}</div>
              <div class="text-xs truncate mt-0.5" style="color: var(--text-muted)">{{ m.url }}</div>
            </div>
            <button
              @click="toggleMonitor(m)"
              class="px-2.5 py-1 rounded-lg text-xs font-medium"
              :style="
                m.enabled
                  ? { background: 'var(--accent-soft)', color: 'var(--accent)' }
                  : { background: 'var(--bg-elevated)', color: 'var(--text-muted)' }
              "
            >
              {{ m.enabled ? "运行中" : "已暂停" }}
            </button>
          </div>
          <div class="text-xs flex flex-wrap gap-3" style="color: var(--text-secondary)">
            <span>曲目：{{ m.track_count }}</span>
            <span>上次新增：{{ m.last_new_count }}</span>
            <span v-if="m.last_review_count" style="color: var(--amber)">待核对：{{ m.last_review_count }}</span>
          </div>
          <div v-if="m.last_message" class="text-[11px]" style="color: var(--text-muted)">{{ m.last_message }}</div>
          <div class="flex items-center justify-end gap-2 pt-1">
            <button @click="syncMonitorNow(m.id)" class="btn-ghost px-3 py-1.5 text-xs">立即同步</button>
            <button @click="deleteMonitor(m.id)" class="btn-ghost px-3 py-1.5 text-xs" style="color: var(--danger)">删除</button>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue";
import { useRoute } from "vue-router";
import { ListMusic, Rss } from "lucide-vue-next";
import { api, formatDuration } from "../api/client";
import VersionPicker from "../components/VersionPicker.vue";
import { useAppStore } from "../stores/app";
import { useDownloadsStore } from "../stores/downloads";

const route = useRoute();
const app = useAppStore();
const downloads = useDownloadsStore();

const activeTab = ref<"url" | "text" | "monitors">("url");
const urlInput = ref(String(route.query.url || ""));
const textInput = ref("");
const quality = ref("");
const parsing = ref(false);
const submitting = ref(false);

const batch = ref<any>(null);
const filterState = ref<string>("all");
const checkedIds = ref<Set<string>>(new Set());
const activeReviewItem = ref<any>(null);
const monitors = ref<any[]>([]);

const tabs = [
  { id: "url" as const, label: "歌单链接解析" },
  { id: "text" as const, label: "文本批量导入" },
  { id: "monitors" as const, label: "歌单订阅" },
];

const filterTabs = [
  { id: "all", label: "全部" },
  { id: "ready", label: "可入队" },
  { id: "in_library", label: "已在库" },
  { id: "needs_review", label: "待核对" },
  { id: "unmatched", label: "未匹配" },
];

const filteredItems = computed(() => {
  if (!batch.value) return [];
  if (filterState.value === "all") return batch.value.items;
  return batch.value.items.filter((i: any) => i.state === filterState.value);
});

function stateLabel(st: string) {
  const map: Record<string, string> = {
    ready: "可入队",
    in_library: "已在库",
    needs_review: "待核对 ›",
    unmatched: "未匹配",
  };
  return map[st] || st;
}

function stateStyle(st: string) {
  if (st === "ready") return { color: "var(--accent)" };
  if (st === "needs_review") return { color: "var(--amber)", background: "var(--amber-soft)" };
  return { color: "var(--text-muted)" };
}

function syncCheckedFromBatch(b: any) {
  const s = new Set<string>();
  for (const it of b.items || []) {
    if (it.checked && it.state === "ready") s.add(it.id);
  }
  checkedIds.value = s;
  const firstReview = (b.items || []).find((i: any) => i.state === "needs_review");
  activeReviewItem.value = firstReview || null;
}

function toggleChecked(id: string) {
  const s = new Set(checkedIds.value);
  if (s.has(id)) s.delete(id);
  else s.add(id);
  checkedIds.value = s;
}

async function parseUrl() {
  parsing.value = true;
  try {
    const payload: Record<string, any> = { url: urlInput.value.trim() };
    if (quality.value) payload.quality = quality.value;
    const res = await api.post("/api/parse/url", payload);
    batch.value = res;
    filterState.value = "all";
    syncCheckedFromBatch(res);
  } catch (e: any) {
    app.notify(e?.message || "链接解析失败", "error");
  } finally {
    parsing.value = false;
  }
}

async function parseText() {
  parsing.value = true;
  try {
    const payload: Record<string, any> = { text: textInput.value };
    if (quality.value) payload.quality = quality.value;
    const res = await api.post("/api/parse/text", payload);
    batch.value = res;
    filterState.value = "all";
    syncCheckedFromBatch(res);
  } catch (e: any) {
    app.notify(e?.message || "文本匹配失败", "error");
  } finally {
    parsing.value = false;
  }
}

async function onConfirmVersion(payload: { itemId: string; candidateIndex: number }) {
  if (!batch.value) return;
  try {
    const res = await api.post(`/api/parse/${batch.value.id}/select-version`, {
      item_id: payload.itemId,
      candidate_index: payload.candidateIndex,
      checked: true,
    });
    const idx = batch.value.items.findIndex((i: any) => i.id === payload.itemId);
    if (idx >= 0) batch.value.items[idx] = res.item;
    batch.value.counts = res.counts;
    const s = new Set(checkedIds.value);
    s.add(payload.itemId);
    checkedIds.value = s;
    const nextReview = batch.value.items.find((i: any) => i.state === "needs_review");
    activeReviewItem.value = nextReview || null;
    app.notify("已确认版本并勾选", "success");
  } catch (e: any) {
    app.notify(e?.message || "确认版本失败", "error");
  }
}

async function onDeferVersion(itemId: string) {
  if (!batch.value) return;
  await api.post(`/api/parse/${batch.value.id}/select-version`, { item_id: itemId, candidate_index: null, checked: false });
  activeReviewItem.value = null;
}

async function onResearchItem(payload: { itemId: string; title: string; artist: string; allowFallbackOnce?: boolean }) {
  if (!batch.value) return;
  try {
    const body: Record<string, any> = {
      item_id: payload.itemId,
      title: payload.title,
      artist: payload.artist,
    };
    if (payload.allowFallbackOnce) body.allow_fallback_once = true;
    const res = await api.post(`/api/parse/${batch.value.id}/research`, body);
    const idx = batch.value.items.findIndex((i: any) => i.id === payload.itemId);
    if (idx >= 0) batch.value.items[idx] = res.item;
    batch.value.counts = res.counts;
    activeReviewItem.value = res.item;
    if (res.item.state === "ready") {
      const s = new Set(checkedIds.value);
      s.add(res.item.id);
      checkedIds.value = s;
    }
  } catch (e: any) {
    app.notify(e?.message || "重新匹配失败", "error");
  }
}

async function submitSelected() {
  if (!batch.value || checkedIds.value.size === 0) return;
  submitting.value = true;
  try {
    const body: Record<string, any> = { item_ids: Array.from(checkedIds.value) };
    if (quality.value) body.quality = quality.value;
    const res = await api.post(`/api/parse/${batch.value.id}/submit`, body);
    await downloads.fetchSnapshot();
    app.notify(`已入队 ${res.created} 首（复用活动任务 ${res.reused} 首）`, "success");
  } catch (e: any) {
    app.notify(e?.message || "提交失败", "error");
  } finally {
    submitting.value = false;
  }
}

async function loadMonitors() {
  try {
    const res = await api.get("/api/monitors");
    monitors.value = res.items || [];
  } catch {
    // ignore
  }
}

async function saveAsMonitor(syncMode: "future_only" | "import_selected" = "future_only") {
  if (!batch.value?.origin_url) return;
  try {
    const res = await api.post("/api/monitors", {
      url: batch.value.origin_url,
      name: batch.value.name,
      sync_mode: syncMode,
      batch_id: batch.value.id,
      selected_item_ids: syncMode === "import_selected" ? Array.from(checkedIds.value) : [],
    });
    await loadMonitors();
    if (!res?.baseline_initialized) {
      app.notify(`订阅「${batch.value.name}」已保存，但初始化基准未完成（已暂停），请稍后手动同步`, "error");
    } else {
      app.notify(
        syncMode === "future_only"
          ? `已保存订阅「${batch.value.name}」（已建立基准，仅同步今后新增）`
          : `已保存订阅「${batch.value.name}」并导入所选曲目`,
        "success"
      );
    }
  } catch (e: any) {
    app.notify(e?.message || "保存订阅失败", "error");
  }
}

async function toggleMonitor(m: any) {
  const res = await api.post(`/api/monitors/${m.id}/toggle`);
  m.enabled = res.enabled;
}

async function syncMonitorNow(id: number) {
  try {
    const res = await api.post(`/api/monitors/${id}/sync`);
    await loadMonitors();
    if (res?.skipped_incomplete) {
      app.notify(res.message || "清单不完整，本次已跳过同步以保护基准", "error");
    } else if (res?.baseline_established && res.enabled === false) {
      app.notify(`已补建基准（共 ${res.track_count} 首），当前仍为暂停状态，可点击启用定时同步`, "info");
    } else if (res?.baseline_established) {
      app.notify(`已建立基准（共 ${res.track_count} 首），今后仅同步新增`, "success");
    } else {
      app.notify(`同步完成：新增入队 ${res.new_enqueued} 首`, "success");
    }
  } catch (e: any) {
    app.notify(e?.message || "同步失败", "error");
  }
}

async function deleteMonitor(id: number) {
  await api.del(`/api/monitors/${id}`);
  await loadMonitors();
}

watch(
  () => route.query.url,
  (val) => {
    if (val) {
      activeTab.value = "url";
      urlInput.value = String(val);
      parseUrl();
    }
  }
);

onMounted(() => {
  loadMonitors();
  if (urlInput.value) parseUrl();
});
</script>
