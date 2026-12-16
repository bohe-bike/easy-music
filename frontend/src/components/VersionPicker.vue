<template>
  <div class="panel p-5 space-y-4">
    <div class="flex items-start justify-between gap-2">
      <div>
        <h3 class="text-base font-bold">核对版本</h3>
        <p class="text-xs mt-0.5" style="color: var(--text-secondary)">
          {{ item.note || "请选择要加入下载队列的录音版本" }}
        </p>
      </div>
      <button @click="$emit('close')" class="p-1.5 rounded-lg btn-ghost lg:hidden" aria-label="关闭核对面板">
        <X class="w-4 h-4" />
      </button>
    </div>

    <!-- Original Track Info -->
    <div class="p-3 rounded-xl flex items-center gap-3" style="background: var(--bg-app); border: 1px solid var(--border-subtle)">
      <div class="w-11 h-11 rounded-lg overflow-hidden shrink-0 flex items-center justify-center" style="background: var(--bg-panel)">
        <img v-if="item.orig_cover_url" :src="item.orig_cover_url" class="w-full h-full object-cover" />
        <Music2 v-else class="w-5 h-5" style="color: var(--text-muted)" />
      </div>
      <div class="min-w-0 flex-1">
        <div class="text-sm font-semibold truncate">{{ item.orig_title }}</div>
        <div class="text-xs truncate" style="color: var(--text-secondary)">
          {{ item.orig_artist || "未知歌手" }} · {{ item.orig_album || "未知专辑" }}
        </div>
      </div>
      <span class="text-xs tabular-nums shrink-0" style="color: var(--text-muted)">
        {{ formatDuration(item.orig_duration_ms) }}
      </span>
    </div>

    <!-- Unmatched -> Allow manual edit & re-search (§5.4) -->
    <div v-if="!item.candidates || !item.candidates.length" class="space-y-3">
      <p class="text-xs" style="color: var(--text-secondary)">未找到候选版本，可修改歌名或歌手后重新匹配：</p>
      <input
        v-model="editTitle"
        placeholder="歌曲名称"
        class="w-full px-3 py-2 rounded-lg text-sm outline-none"
        style="background: var(--bg-app); border: 1px solid var(--border-subtle); color: var(--text-primary)"
      />
      <input
        v-model="editArtist"
        placeholder="歌手（可选）"
        class="w-full px-3 py-2 rounded-lg text-sm outline-none"
        style="background: var(--bg-app); border: 1px solid var(--border-subtle); color: var(--text-primary)"
      />
      <label class="flex items-center gap-2 text-xs cursor-pointer" style="color: var(--text-secondary)">
        <input v-model="allowFallbackOnce" type="checkbox" class="accent-emerald-400" />
        <span>仅本次允许跨源匹配（不改动批次默认策略）</span>
      </label>
      <button
        @click="$emit('research', { itemId: item.id, title: editTitle, artist: editArtist, allowFallbackOnce })"
        class="btn-primary w-full py-2 text-sm"
        :disabled="!editTitle.trim()"
      >
        重新匹配候选
      </button>
    </div>

    <!-- Candidate Radio List -->
    <div v-else class="space-y-2.5">
      <div class="text-xs font-medium" style="color: var(--text-secondary)">选择要加入队列的版本</div>
      <div
        v-for="(cand, idx) in item.candidates"
        :key="idx"
        @click="selectedIdx = idx"
        class="p-3 rounded-xl cursor-pointer transition-all"
        :style="
          selectedIdx === idx
            ? { background: 'var(--accent-soft)', border: '1px solid var(--accent)' }
            : { background: 'var(--bg-app)', border: '1px solid var(--border-subtle)' }
        "
      >
        <div class="flex items-center justify-between gap-2">
          <div class="flex items-center gap-2 min-w-0">
            <span
              class="w-4 h-4 rounded-full border flex items-center justify-center shrink-0"
              :style="selectedIdx === idx ? { borderColor: 'var(--accent)' } : { borderColor: 'var(--text-muted)' }"
            >
              <span v-if="selectedIdx === idx" class="w-2 h-2 rounded-full" style="background: var(--accent)" />
            </span>
            <span class="text-sm font-semibold truncate">{{ cand.version_tag || "录音室版" }}</span>
          </div>
          <span
            class="text-xs font-medium tabular-nums shrink-0"
            :style="cand.duration_diff_ms > 3000 ? { color: 'var(--amber)' } : { color: 'var(--accent)' }"
          >
            {{ formatDuration(cand.track.duration_ms) }}
          </span>
        </div>

        <div class="mt-1 pl-6 text-xs flex items-center justify-between gap-2" style="color: var(--text-secondary)">
          <span class="truncate">
            {{ sourceLabel(cand.track.source) }} · {{ (cand.chosen_quality || "320k").toUpperCase() }} ·
            {{ cand.track.artist }} - {{ cand.track.album || "单曲" }}
          </span>
          <button
            @click.stop="previewCandidate(cand)"
            class="shrink-0 p-1 rounded hover:bg-white/10"
            style="color: var(--accent)"
            title="试听该候选版本"
          >
            <Play class="w-3.5 h-3.5" />
          </button>
        </div>
        <div class="mt-1 pl-6 text-[11px]" :style="cand.duration_diff_ms > 3000 || cand.quality_downgraded ? { color: 'var(--amber)' } : { color: 'var(--text-muted)' }">
          {{ cand.diff_summary }}
        </div>
      </div>

      <div class="flex items-center gap-2.5 pt-2">
        <button @click="$emit('defer', item.id)" class="btn-ghost flex-1 py-2.5 text-sm">稍后处理</button>
        <button @click="$emit('confirm', { itemId: item.id, candidateIndex: selectedIdx })" class="btn-primary flex-1 py-2.5 text-sm">
          确认版本
        </button>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, watch } from "vue";
import { Music2, Play, X } from "lucide-vue-next";
import { formatDuration } from "../api/client";
import { usePlayerStore } from "../stores/player";

const props = defineProps<{ item: any }>();
defineEmits<{
  (e: "confirm", payload: { itemId: string; candidateIndex: number }): void;
  (e: "defer", itemId: string): void;
  (e: "research", payload: { itemId: string; title: string; artist: string; allowFallbackOnce?: boolean }): void;
  (e: "close"): void;
}>();

const player = usePlayerStore();
const selectedIdx = ref(0);
const editTitle = ref(props.item.orig_title || "");
const editArtist = ref(props.item.orig_artist || "");
const allowFallbackOnce = ref(false);

watch(
  () => props.item,
  (val) => {
    selectedIdx.value = 0;
    editTitle.value = val?.orig_title || "";
    editArtist.value = val?.orig_artist || "";
    allowFallbackOnce.value = false;
  }
);

function sourceLabel(s: string) {
  const map: Record<string, string> = { kw: "酷我", netease: "网易云", qqvip: "QQ音乐", kg: "酷狗", ytmusic: "YouTube Music" };
  return map[s] || s;
}

function previewCandidate(cand: any) {
  const t = cand.track;
  player.playTrack({
    uid: `cand:${t.source}:${t.song_id}`,
    title: t.title,
    artist: t.artist,
    album: t.album,
    cover_url: t.cover_url,
    duration_ms: t.duration_ms,
    source: t.source,
    song_id: t.song_id,
    version_tag: t.version_tag || cand.version_tag || "",
  });
}
</script>
