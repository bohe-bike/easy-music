import { defineStore } from "pinia";
import { ref, computed } from "vue";
import { api } from "../api/client";

export interface PlayableTrack {
  uid: string;
  title: string;
  artist: string;
  album: string;
  cover_url?: string;
  duration_ms: number;
  // Either local library_track_id OR online source + song_id
  local_id?: number;
  source?: string;
  song_id?: string;
  quality?: string;
  version_tag?: string;
  is_favorite?: boolean;
}

export interface LyricLine {
  timeSec: number;
  text: string;
}

function parseLrc(raw: string): LyricLine[] {
  const lines: LyricLine[] = [];
  const re = /\[(\d{1,2}):(\d{2})(?:[.:](\d{1,3}))?\](.*)/;
  for (const row of raw.split(/\r?\n/)) {
    const m = re.exec(row.trim());
    if (!m) continue;
    const mins = parseInt(m[1], 10);
    const secs = parseInt(m[2], 10);
    const frac = m[3] ? parseInt(m[3].padEnd(3, "0"), 10) / 1000 : 0;
    const text = m[4].trim();
    if (text) lines.push({ timeSec: mins * 60 + secs + frac, text });
  }
  return lines.sort((a, b) => a.timeSec - b.timeSec);
}

const STORAGE_KEY = "easy_music_player_state_v1";

export const usePlayerStore = defineStore("player", () => {
  // Single global audio instance (§5.5)
  const audio = new Audio();
  audio.preload = "metadata";

  const queue = ref<PlayableTrack[]>([]);
  const currentIndex = ref<number>(-1);
  const playing = ref(false);
  const currentTime = ref(0);
  const duration = ref(0);
  const volume = ref(0.85);
  const mode = ref<"sequence" | "shuffle" | "repeat_one">("sequence");
  const errorMsg = ref("");
  const lyricLines = ref<LyricLine[]>([]);
  const lyricLoading = ref(false);
  const showLyrics = ref(false);
  const showQueue = ref(false);

  audio.volume = volume.value;

  const currentTrack = computed<PlayableTrack | null>(() =>
    currentIndex.value >= 0 && currentIndex.value < queue.value.length ? queue.value[currentIndex.value] : null
  );

  // Restore saved queue & position on reload (§5.5: user clicks play to resume)
  try {
    const saved = localStorage.getItem(STORAGE_KEY);
    if (saved) {
      const parsed = JSON.parse(saved);
      if (Array.isArray(parsed.queue)) queue.value = parsed.queue.slice(0, 100);
      if (typeof parsed.currentIndex === "number") currentIndex.value = parsed.currentIndex;
      if (typeof parsed.volume === "number") {
        volume.value = parsed.volume;
        audio.volume = parsed.volume;
      }
    }
  } catch {
    // ignore
  }

  function persistState() {
    try {
      localStorage.setItem(
        STORAGE_KEY,
        JSON.stringify({ queue: queue.value, currentIndex: currentIndex.value, volume: volume.value })
      );
    } catch {
      // ignore
    }
  }

  function buildAudioUrl(tr: PlayableTrack): string {
    if (tr.local_id) {
      return api.withTokenQuery(`/api/library/${tr.local_id}/stream`);
    }
    const qs = new URLSearchParams({
      quality: tr.quality || "320k",
      title: tr.title,
      artist: tr.artist,
      album: tr.album || "",
      duration_ms: String(tr.duration_ms || 0),
      version_tag: tr.version_tag || "",
    });
    return api.withTokenQuery(`/api/stream/${tr.source || "kw"}/${tr.song_id}?${qs.toString()}`);
  }

  async function loadLyrics(tr: PlayableTrack) {
    lyricLines.value = [];
    lyricLoading.value = true;
    try {
      let res: { lyric?: string };
      if (tr.local_id) {
        res = await api.get(`/api/library/${tr.local_id}/lyric`);
      } else {
        const qs = new URLSearchParams({
          title: tr.title,
          artist: tr.artist,
          album: tr.album || "",
          duration_ms: String(tr.duration_ms || 0),
          version_tag: tr.version_tag || "",
        });
        res = await api.get(`/api/lyric/${tr.source || "kw"}/${tr.song_id}?${qs.toString()}`);
      }
      lyricLines.value = parseLrc(res.lyric || "");
    } catch {
      lyricLines.value = [];
    } finally {
      lyricLoading.value = false;
    }
  }

  async function playAt(index: number) {
    if (index < 0 || index >= queue.value.length) return;
    currentIndex.value = index;
    const tr = queue.value[index];
    errorMsg.value = "";
    persistState();

    audio.src = buildAudioUrl(tr);
    loadLyrics(tr);
    try {
      await audio.play();
      playing.value = true;
    } catch (e: any) {
      playing.value = false;
      errorMsg.value = e?.message || "无法播放当前音频";
    }
  }

  function playTrack(tr: PlayableTrack) {
    const existing = queue.value.findIndex((x) => x.uid === tr.uid);
    if (existing >= 0) {
      playAt(existing);
    } else {
      queue.value.splice(currentIndex.value + 1, 0, tr);
      playAt(currentIndex.value + 1);
    }
  }

  function playNextInQueue(tr: PlayableTrack) {
    const existing = queue.value.findIndex((x) => x.uid === tr.uid);
    if (existing >= 0) queue.value.splice(existing, 1);
    const insertIdx = Math.max(0, currentIndex.value + 1);
    queue.value.splice(insertIdx, 0, tr);
    persistState();
  }

  function appendToQueue(tr: PlayableTrack) {
    if (!queue.value.some((x) => x.uid === tr.uid)) {
      queue.value.push(tr);
      persistState();
    }
  }

  function playAll(tracks: PlayableTrack[], startIndex = 0) {
    if (!tracks.length) return;
    queue.value = [...tracks];
    playAt(startIndex);
  }

  function togglePlay() {
    if (!currentTrack.value) return;
    if (!audio.src) {
      playAt(currentIndex.value);
      return;
    }
    if (playing.value) {
      audio.pause();
      playing.value = false;
    } else {
      audio.play().then(() => (playing.value = true)).catch(() => {});
    }
  }

  function next() {
    if (!queue.value.length) return;
    if (mode.value === "shuffle" && queue.value.length > 1) {
      let idx = Math.floor(Math.random() * queue.value.length);
      if (idx === currentIndex.value) idx = (idx + 1) % queue.value.length;
      playAt(idx);
      return;
    }
    playAt((currentIndex.value + 1) % queue.value.length);
  }

  function prev() {
    if (!queue.value.length) return;
    playAt((currentIndex.value - 1 + queue.value.length) % queue.value.length);
  }

  function seek(sec: number) {
    if (!isNaN(sec) && isFinite(sec)) {
      audio.currentTime = sec;
      currentTime.value = sec;
    }
  }

  function setVolume(v: number) {
    volume.value = Math.max(0, Math.min(1, v));
    audio.volume = volume.value;
    persistState();
  }

  function cycleMode() {
    const order: Array<"sequence" | "shuffle" | "repeat_one"> = ["sequence", "shuffle", "repeat_one"];
    mode.value = order[(order.indexOf(mode.value) + 1) % order.length];
  }

  function removeFromQueue(idx: number) {
    if (idx < 0 || idx >= queue.value.length) return;
    queue.value.splice(idx, 1);
    if (idx < currentIndex.value) currentIndex.value--;
    else if (idx === currentIndex.value) {
      if (queue.value.length) playAt(Math.min(idx, queue.value.length - 1));
      else {
        audio.pause();
        playing.value = false;
        currentIndex.value = -1;
      }
    }
    persistState();
  }

  audio.addEventListener("timeupdate", () => {
    currentTime.value = audio.currentTime;
  });
  audio.addEventListener("loadedmetadata", () => {
    duration.value = audio.duration || 0;
  });
  audio.addEventListener("ended", () => {
    if (mode.value === "repeat_one") {
      audio.currentTime = 0;
      audio.play().catch(() => {});
    } else {
      next();
    }
  });
  audio.addEventListener("error", () => {
    playing.value = false;
    errorMsg.value = "音频加载失败，已尝试跳过或可切换其他版本";
  });

  return {
    queue,
    currentIndex,
    currentTrack,
    playing,
    currentTime,
    duration,
    volume,
    mode,
    errorMsg,
    lyricLines,
    lyricLoading,
    showLyrics,
    showQueue,
    playTrack,
    playNextInQueue,
    appendToQueue,
    playAll,
    playAt,
    togglePlay,
    next,
    prev,
    seek,
    setVolume,
    cycleMode,
    removeFromQueue,
  };
});
