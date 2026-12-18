<template>
  <!-- Lyrics Slide-over / Mobile Sheet (z-[60], above MiniPlayer & tab bar, never occluded) -->
  <div
    v-if="player.showLyrics && player.currentTrack"
    class="em-modal-backdrop fixed inset-0 z-[60] md:inset-auto md:bottom-24 md:right-6 md:w-96 flex items-end md:block bg-black/60 md:bg-transparent md:backdrop-blur-none"
    @click.self="player.showLyrics = false"
  >
    <div
      class="em-modal-card panel relative overflow-hidden w-full md:w-96 p-5 shadow-2xl h-[75dvh] md:h-[62vh] flex flex-col rounded-b-none md:rounded-2xl"
      style="padding-bottom: calc(1.25rem + env(safe-area-inset-bottom))"
    >
      <!-- Ambient blurred album art inside Lyrics Sheet -->
      <div
        v-if="player.currentTrack.cover_url"
        class="absolute inset-0 -z-10 pointer-events-none opacity-25 scale-125"
        :style="{
          backgroundImage: `url(${player.currentTrack.cover_url})`,
          backgroundSize: 'cover',
          backgroundPosition: 'center',
          filter: 'blur(42px) saturate(180%)',
        }"
      />
      <div class="flex items-center justify-between pb-3 border-b shrink-0" style="border-color: var(--border-subtle)">
        <div class="flex items-center gap-3 min-w-0 pr-2">
          <img
            v-if="player.currentTrack.cover_url"
            :src="player.currentTrack.cover_url"
            alt="cover"
            class="w-10 h-10 rounded-xl object-cover shrink-0 shadow-md"
          />
          <div class="min-w-0">
            <div class="font-semibold text-sm truncate">{{ player.currentTrack.title }}</div>
            <div class="text-xs truncate" style="color: var(--text-secondary)">{{ player.currentTrack.artist }}</div>
          </div>
        </div>
        <button @click="player.showLyrics = false" class="p-2 rounded-lg btn-ghost shrink-0" aria-label="关闭歌词">
          <X class="w-4 h-4" />
        </button>
      </div>
      <div
        ref="lyricContainer"
        @wheel.passive="onUserLyricScroll"
        @touchstart.passive="onUserLyricScroll"
        class="lyrics-mask flex-1 overflow-y-auto py-16 space-y-3 text-center text-sm scroll-smooth"
      >
        <p v-if="player.lyricLoading" style="color: var(--text-muted)">正在加载歌词...</p>
        <p v-else-if="!player.lyricLines.length" style="color: var(--text-muted)">暂无同步歌词</p>
        <button
          v-for="(line, idx) in player.lyricLines"
          :key="idx"
          :ref="(el) => setLyricLineRef(el, idx)"
          @click="player.seek(line.timeSec)"
          class="block w-full transition-all duration-300 px-3 py-1.5 rounded-lg hover:bg-white/5 cursor-pointer"
          :class="idx === activeLyricIndex ? 'lyric-line--active' : ''"
          :style="
            idx === activeLyricIndex
              ? {}
              : { color: 'var(--text-secondary)', opacity: Math.abs(idx - activeLyricIndex) <= 2 ? 0.78 : 0.42 }
          "
        >
          {{ line.text }}
        </button>
      </div>

      <!-- Mobile Now-Playing Progress Bar & Controls inside Lyrics Sheet -->
      <div class="md:hidden pt-3 border-t space-y-2.5 shrink-0" style="border-color: var(--border-subtle)">
        <div class="space-y-0.5">
          <input
            type="range"
            min="0"
            :max="effectiveDuration || 1"
            step="0.5"
            :value="displayedTime"
            :disabled="!player.currentTrack || effectiveDuration <= 0"
            :style="{ '--pct': `${progressPct}%` }"
            :aria-valuetext="`${formatDuration(displayedTime * 1000)} / ${formatDuration(effectiveDuration * 1000)}`"
            aria-label="播放进度"
            @pointerdown="onSeekStart"
            @touchstart.passive="onSeekStart"
            @input="onSeekInput"
            @change="onSeekCommit"
            @pointerup="onSeekEnd"
            @pointercancel="onSeekEnd"
            @touchend="onSeekEnd"
            @touchcancel="onSeekEnd"
            class="em-slider em-slider--touch w-full"
          />
          <div class="flex items-center justify-between text-[11px] tabular-nums" style="color: var(--text-muted)">
            <span>{{ formatDuration(displayedTime * 1000) }}</span>
            <span>{{ formatDuration(effectiveDuration * 1000) }}</span>
          </div>
        </div>
        <div class="flex items-center justify-between px-1">
          <button
            @click="player.cycleMode()"
            class="p-2 rounded-lg hover:bg-white/10"
            style="color: var(--text-secondary)"
            :title="modeTitle"
            :aria-label="modeTitle"
          >
            <Shuffle v-if="player.mode === 'shuffle'" class="w-4 h-4" style="color: var(--accent)" />
            <Repeat1 v-else-if="player.mode === 'repeat_one'" class="w-4 h-4" style="color: var(--accent)" />
            <Repeat v-else class="w-4 h-4" />
          </button>
          <div class="flex items-center gap-4">
            <button @click="player.prev()" class="p-2 rounded-lg hover:bg-white/10" aria-label="上一首">
              <SkipBack class="w-5 h-5" />
            </button>
            <button
              @click="player.togglePlay()"
              class="w-11 h-11 !rounded-full flex items-center justify-center btn-primary shadow-md"
              :disabled="!player.currentTrack"
              aria-label="播放或暂停"
            >
              <Pause v-if="player.playing" class="w-5 h-5" />
              <Play v-else class="w-5 h-5 ml-0.5" />
            </button>
            <button @click="player.next()" class="p-2 rounded-lg hover:bg-white/10" aria-label="下一首">
              <SkipForward class="w-5 h-5" />
            </button>
          </div>
          <button
            v-if="player.currentTrack && !player.currentTrack.local_id"
            @click="downloadCurrent"
            class="p-2 rounded-lg hover:bg-white/10"
            style="color: var(--text-secondary)"
            title="下载当前歌曲"
            aria-label="下载当前歌曲"
          >
            <Download class="w-4 h-4" />
          </button>
          <span v-else class="w-8" />
        </div>
      </div>
    </div>
  </div>

  <!-- Queue Drawer / Mobile Sheet (z-[60], never occluded) -->
  <div
    v-if="player.showQueue"
    class="em-modal-backdrop fixed inset-0 z-[60] md:inset-auto md:bottom-24 md:right-6 md:w-96 flex items-end md:block bg-black/60 md:bg-transparent md:backdrop-blur-none"
    @click.self="player.showQueue = false"
  >
    <div
      class="em-modal-card panel w-full md:w-96 p-4 shadow-2xl h-[70dvh] md:h-[60vh] flex flex-col rounded-b-none md:rounded-2xl"
      style="padding-bottom: calc(1rem + env(safe-area-inset-bottom))"
    >
      <div class="flex items-center justify-between pb-3 border-b shrink-0" style="border-color: var(--border-subtle)">
        <span class="font-semibold text-sm">播放队列 ({{ player.queue.length }})</span>
        <button @click="player.showQueue = false" class="p-2 rounded-lg btn-ghost" aria-label="关闭队列">
          <X class="w-4 h-4" />
        </button>
      </div>
      <div class="flex-1 overflow-y-auto divide-y mt-1">
        <div v-if="!player.queue.length" class="py-8 text-center text-xs" style="color: var(--text-muted)">
          队列为空，点击任意歌曲开始试听
        </div>
        <div
          v-for="(tr, idx) in player.queue"
          :key="tr.uid"
          class="py-2.5 px-2 flex items-center justify-between gap-2 rounded-lg cursor-pointer hover:bg-white/5"
          @click="player.playAt(idx)"
        >
          <div class="min-w-0 flex-1 flex items-center gap-2.5">
            <span class="text-[11px] w-5 text-right tabular-nums shrink-0" style="color: var(--text-muted)">
              {{ idx + 1 }}
            </span>
            <div class="min-w-0 flex-1">
              <div
                class="text-sm truncate flex items-center gap-2"
                :style="idx === player.currentIndex ? { color: 'var(--accent)', fontWeight: 600 } : {}"
              >
                <span class="truncate">{{ tr.title }}</span>
                <span v-if="idx === player.currentIndex && player.playing" class="eq" aria-hidden="true"><span /><span /><span /></span>
              </div>
              <div class="text-xs truncate" style="color: var(--text-muted)">{{ tr.artist }}</div>
            </div>
          </div>
          <button
            @click.stop="player.removeFromQueue(idx)"
            class="p-1.5 rounded hover:bg-white/10"
            style="color: var(--text-muted)"
            aria-label="移出队列"
          >
            <X class="w-3.5 h-3.5" />
          </button>
        </div>
      </div>
    </div>
  </div>

  <!-- Persistent Bottom Mini-Player -->
  <div
    class="fixed bottom-14 md:bottom-0 left-0 right-0 z-30 h-16 md:h-20 glass-bar px-3 md:px-6 flex items-center gap-2.5 md:gap-6"
    :class="{ 'is-playing': player.playing }"
  >
    <!-- Mobile floating seek timestamp pill while dragging -->
    <div
      v-if="isSeeking && player.currentTrack"
      class="md:hidden absolute -top-9 left-1/2 -translate-x-1/2 px-2.5 py-1 rounded-full text-[11px] font-medium tabular-nums shadow-lg pointer-events-none"
      style="background: var(--bg-elevated); border: 1px solid var(--border-strong); color: var(--accent)"
    >
      {{ formatDuration(displayedTime * 1000) }} / {{ formatDuration(effectiveDuration * 1000) }}
    </div>

    <!-- Mobile interactive top-edge seekable progress bar (generous 24px touch hit target) -->
    <div class="md:hidden absolute -top-[11px] left-0 right-0 z-10" @click.stop>
      <input
        type="range"
        min="0"
        :max="effectiveDuration || 1"
        step="0.5"
        :value="displayedTime"
        :disabled="!player.currentTrack || effectiveDuration <= 0"
        :style="{ '--pct': `${progressPct}%` }"
        :aria-valuetext="`${formatDuration(displayedTime * 1000)} / ${formatDuration(effectiveDuration * 1000)}`"
        aria-label="播放进度"
        @pointerdown="onSeekStart"
        @touchstart.passive="onSeekStart"
        @input="onSeekInput"
        @change="onSeekCommit"
        @pointerup="onSeekEnd"
        @pointercancel="onSeekEnd"
        @touchend="onSeekEnd"
        @touchcancel="onSeekEnd"
        class="em-slider em-slider--edge w-full"
      />
    </div>

    <!-- Left: Cover + Track Info -->
    <div
      class="flex items-center gap-2.5 md:gap-3 flex-1 md:flex-none md:w-64 min-w-0 cursor-pointer md:cursor-default"
      @click="onMobileBarTap"
    >
      <div
        class="cover-ring w-10 h-10 md:w-12 md:h-12 rounded-xl overflow-hidden shrink-0 flex items-center justify-center"
        :class="{ 'is-playing': player.playing }"
        style="background: var(--bg-panel)"
      >
        <img
          v-if="player.currentTrack?.cover_url"
          :src="player.currentTrack.cover_url"
          alt="cover"
          class="w-full h-full object-cover"
        />
        <Music2 v-else class="w-5 h-5" style="color: var(--text-muted)" />
      </div>
      <div class="min-w-0 flex-1">
        <div class="text-sm font-medium truncate flex items-center gap-2">
          <span class="truncate">{{ player.currentTrack?.title || "未在播放" }}</span>
          <span v-if="player.playing" class="eq" aria-hidden="true"><span /><span /><span /></span>
        </div>
        <div class="text-xs truncate flex items-center gap-1.5" style="color: var(--text-secondary)">
          <span class="truncate">{{ player.currentTrack?.artist || "选择一首歌开始试听" }}</span>
          <span
            v-if="player.currentTrack?.local_id"
            class="px-1 py-0.2 rounded text-[10px] shrink-0"
            style="background: var(--accent-soft); color: var(--accent)"
          >
            本地
          </span>
        </div>
      </div>
    </div>

    <!-- Center: Controls & Progress -->
    <div class="flex flex-col items-center justify-center md:flex-1 md:max-w-2xl md:mx-auto shrink-0">
      <div class="flex items-center gap-1.5 sm:gap-3 md:gap-4">
        <button @click="player.cycleMode()" class="hidden sm:block p-1.5 rounded-lg" style="color: var(--text-secondary)" :title="modeTitle">
          <Shuffle v-if="player.mode === 'shuffle'" class="w-4 h-4" style="color: var(--accent)" />
          <Repeat1 v-else-if="player.mode === 'repeat_one'" class="w-4 h-4" style="color: var(--accent)" />
          <Repeat v-else class="w-4 h-4" />
        </button>
        <button @click="player.prev()" class="hidden sm:block p-1.5 rounded-lg hover:bg-white/10" aria-label="上一首">
          <SkipBack class="w-4 h-4" />
        </button>
        <button
          @click="player.togglePlay()"
          class="w-9 h-9 md:w-10 md:h-10 !rounded-full flex items-center justify-center btn-primary shadow-md"
          :disabled="!player.currentTrack"
          aria-label="播放或暂停"
        >
          <Pause v-if="player.playing" class="w-4 h-4" />
          <Play v-else class="w-4 h-4 ml-0.5" />
        </button>
        <button @click="player.next()" class="p-1.5 rounded-lg hover:bg-white/10" aria-label="下一首">
          <SkipForward class="w-4 h-4" />
        </button>
      </div>

      <div class="hidden md:flex items-center gap-2.5 w-full mt-0.5">
        <span class="text-[11px] w-10 text-right tabular-nums leading-none" style="color: var(--text-muted)">
          {{ formatDuration(displayedTime * 1000) }}
        </span>
        <input
          type="range"
          min="0"
          :max="effectiveDuration || 1"
          step="0.5"
          :value="displayedTime"
          :disabled="!player.currentTrack || effectiveDuration <= 0"
          :style="{ '--pct': `${progressPct}%` }"
          :aria-valuetext="`${formatDuration(displayedTime * 1000)} / ${formatDuration(effectiveDuration * 1000)}`"
          aria-label="播放进度"
          @pointerdown="onSeekStart"
          @touchstart.passive="onSeekStart"
          @input="onSeekInput"
          @change="onSeekCommit"
          @pointerup="onSeekEnd"
          @pointercancel="onSeekEnd"
          @touchend="onSeekEnd"
          @touchcancel="onSeekEnd"
          class="em-slider flex-1"
        />
        <span class="text-[11px] w-10 tabular-nums leading-none" style="color: var(--text-muted)">
          {{ formatDuration(effectiveDuration * 1000) }}
        </span>
      </div>
    </div>

    <!-- Right: Lyrics, Download Current Track, Volume, Queue -->
    <div class="flex items-center justify-end gap-1 md:gap-2.5 shrink-0">
      <button
        @click="
          player.showLyrics = !player.showLyrics;
          if (player.showLyrics) player.showQueue = false;
        "
        class="px-2 py-1.5 rounded-lg text-xs font-medium hover:bg-white/10"
        :style="player.showLyrics ? { color: 'var(--accent)', background: 'var(--accent-soft)' } : { color: 'var(--text-secondary)' }"
        aria-label="歌词"
      >
        词
      </button>

      <button
        v-if="player.currentTrack && !player.currentTrack.local_id"
        @click="downloadCurrent"
        class="hidden sm:flex p-2 rounded-lg hover:bg-white/10"
        style="color: var(--text-secondary)"
        title="下载当前正在试听的歌曲"
        aria-label="下载当前歌曲"
      >
        <Download class="w-4 h-4" />
      </button>

      <div class="hidden lg:flex items-center gap-2 w-24">
        <Volume2 class="w-4 h-4 shrink-0" style="color: var(--text-secondary)" />
        <input
          type="range"
          min="0"
          max="1"
          step="0.02"
          :value="player.volume"
          :style="{ '--pct': `${Math.round(player.volume * 100)}%` }"
          @input="player.setVolume(Number(($event.target as HTMLInputElement).value))"
          class="em-slider w-full"
        />
      </div>

      <button
        @click="
          player.showQueue = !player.showQueue;
          if (player.showQueue) player.showLyrics = false;
        "
        class="p-2 rounded-lg hover:bg-white/10"
        :style="player.showQueue ? { color: 'var(--accent)', background: 'var(--accent-soft)' } : { color: 'var(--text-secondary)' }"
        aria-label="播放队列"
      >
        <ListMusic class="w-4 h-4" />
      </button>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, ref, watch } from "vue";
import {
  Download,
  ListMusic,
  Music2,
  Pause,
  Play,
  Repeat,
  Repeat1,
  Shuffle,
  SkipBack,
  SkipForward,
  Volume2,
  X,
} from "lucide-vue-next";
import { formatDuration } from "../api/client";
import { useAppStore } from "../stores/app";
import { useDownloadsStore } from "../stores/downloads";
import { usePlayerStore } from "../stores/player";

const player = usePlayerStore();
const downloads = useDownloadsStore();
const app = useAppStore();

const lyricContainer = ref<HTMLElement | null>(null);
const lyricLineEls: Record<number, HTMLElement> = {};
let userScrollingUntil = 0;

const isSeeking = ref(false);
const seekDraftSec = ref(0);

const effectiveDuration = computed(() => {
  if (player.duration && isFinite(player.duration) && player.duration > 0) return player.duration;
  return (player.currentTrack?.duration_ms || 0) / 1000;
});

const displayedTime = computed(() => (isSeeking.value ? seekDraftSec.value : player.currentTime));

function onSeekStart() {
  if (!player.currentTrack || effectiveDuration.value <= 0) return;
  isSeeking.value = true;
  seekDraftSec.value = player.currentTime;
}

function onSeekInput(e: Event) {
  const val = Number((e.target as HTMLInputElement).value);
  if (!isFinite(val)) return;
  seekDraftSec.value = val;
  if (!isSeeking.value) {
    // Keyboard ArrowLeft/ArrowRight or direct click without pointerdown
    player.seek(val);
  }
}

function onSeekCommit(e: Event) {
  const val = Number((e.target as HTMLInputElement).value);
  if (isFinite(val)) {
    seekDraftSec.value = val;
    player.seek(val);
  }
  isSeeking.value = false;
}

function onSeekEnd() {
  if (isSeeking.value) {
    player.seek(seekDraftSec.value);
    isSeeking.value = false;
  }
}

function setLyricLineRef(el: any, idx: number) {
  if (el instanceof HTMLElement) {
    lyricLineEls[idx] = el;
  }
}

function onUserLyricScroll() {
  // Pause auto-scroll for 3s when user manually scrolls lyrics
  userScrollingUntil = Date.now() + 3000;
}

function scrollActiveLyricIntoView(idx: number, smooth = true) {
  if (idx < 0 || !player.showLyrics) return;
  if (Date.now() < userScrollingUntil) return;
  const container = lyricContainer.value;
  const lineEl = lyricLineEls[idx];
  if (!container || !lineEl) return;
  const targetTop = lineEl.offsetTop - container.clientHeight / 2 + lineEl.clientHeight / 2;
  container.scrollTo({ top: Math.max(0, targetTop), behavior: smooth ? "smooth" : "auto" });
}

const modeTitle = computed(() => {
  if (player.mode === "shuffle") return "随机播放";
  if (player.mode === "repeat_one") return "单曲循环";
  return "顺序播放";
});

const progressPct = computed(() => {
  const dur = effectiveDuration.value;
  if (!dur || dur <= 0) return 0;
  return Math.max(0, Math.min(100, (displayedTime.value / dur) * 100));
});

const activeLyricIndex = computed(() => {
  const t = player.currentTime;
  let active = -1;
  for (let i = 0; i < player.lyricLines.length; i++) {
    if (player.lyricLines[i].timeSec <= t + 0.25) active = i;
    else break;
  }
  return active;
});

watch(activeLyricIndex, (idx) => {
  nextTick(() => scrollActiveLyricIntoView(idx, true));
});

watch(
  () => player.showLyrics,
  (open) => {
    if (open) {
      userScrollingUntil = 0;
      nextTick(() => scrollActiveLyricIntoView(activeLyricIndex.value, false));
    }
  }
);

function onMobileBarTap() {
  if (window.innerWidth < 768 && player.currentTrack) {
    player.showLyrics = !player.showLyrics;
    if (player.showLyrics) player.showQueue = false;
  }
}

async function downloadCurrent() {
  const tr = player.currentTrack;
  if (!tr || tr.local_id) return;
  try {
    await downloads.enqueueTrack({
      source: tr.source || "kw",
      song_id: tr.song_id || "",
      title: tr.title,
      artist: tr.artist,
      album: tr.album,
      cover_url: tr.cover_url || "",
      duration_ms: tr.duration_ms || 0,
    });
    app.notify(`已加入下载队列：《${tr.title}》`, "success");
  } catch (e: any) {
    app.notify(e?.message || "加入队列失败", "error");
  }
}
</script>
