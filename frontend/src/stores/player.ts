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
  // Single global audio instance reused across tracks (required for iOS/Android background continuation, §5.5)
  const audio = new Audio();
  audio.preload = "auto";
  (audio as HTMLAudioElement & { playsInline?: boolean }).playsInline = true;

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

  const MAX_CONSECUTIVE_ERRORS = 3;
  const WARM_TTL_MS = 480_000; // 8 min (< backend 600s TTL) so long tracks re-warm cleanly (P2-11)
  const MAX_WARM_ATTEMPTS = 2;
  let consecutiveErrors = 0;
  let errorSkipTimer: number | undefined;
  let pendingShuffleNext: number | null = null;
  let playbackRequestId = 0;
  let warmState: {
    key: string;
    status: "idle" | "in_flight" | "succeeded" | "failed";
    succeededAt: number;
    attempts: number;
  } = { key: "", status: "idle", succeededAt: 0, attempts: 0 };
  let lastPositionSyncMs = 0;

  function resetWarmState() {
    warmState = { key: "", status: "idle", succeededAt: 0, attempts: 0 };
  }

  audio.volume = volume.value;

  function toAbsoluteUrl(url?: string): string {
    if (!url) return "";
    try {
      return new URL(url, window.location.origin).href;
    } catch {
      return url;
    }
  }

  function updateMediaSessionMetadata(tr: PlayableTrack | null) {
    if (typeof navigator === "undefined" || !("mediaSession" in navigator)) return;
    try {
      if (!tr) {
        navigator.mediaSession.metadata = null;
        return;
      }
      const cover = toAbsoluteUrl(tr.cover_url);
      navigator.mediaSession.metadata = new MediaMetadata({
        title: tr.title || "未知歌曲",
        artist: tr.artist || "未知歌手",
        album: tr.album || "Easy Music",
        artwork: cover ? [{ src: cover, sizes: "512x512" }] : [],
      });
    } catch {
      // Ignore browsers without full MediaMetadata support
    }
  }

  function updateMediaSessionPlaybackState(state: "none" | "paused" | "playing") {
    if (typeof navigator === "undefined" || !("mediaSession" in navigator)) return;
    try {
      navigator.mediaSession.playbackState = state;
    } catch {
      // ignore
    }
  }

  function updateMediaSessionPosition(force = false) {
    if (typeof navigator === "undefined" || !("mediaSession" in navigator)) return;
    if (typeof navigator.mediaSession.setPositionState !== "function") return;
    const now = Date.now();
    if (!force && now - lastPositionSyncMs < 1000) return;
    const dur = audio.duration;
    const pos = audio.currentTime;
    if (!isFinite(dur) || dur <= 0 || !isFinite(pos) || pos < 0) return;
    lastPositionSyncMs = now;
    try {
      navigator.mediaSession.setPositionState({
        duration: dur,
        playbackRate: audio.playbackRate || 1,
        position: Math.min(pos, dur),
      });
    } catch {
      // ignore invalid position state during transition
    }
  }

  function resolveNextIndex(consumeShuffle = false): number {
    if (!queue.value.length) return -1;
    if (mode.value === "shuffle" && queue.value.length > 1) {
      if (
        pendingShuffleNext !== null &&
        pendingShuffleNext >= 0 &&
        pendingShuffleNext < queue.value.length &&
        pendingShuffleNext !== currentIndex.value
      ) {
        const picked = pendingShuffleNext;
        if (consumeShuffle) pendingShuffleNext = null;
        return picked;
      }
      let idx = Math.floor(Math.random() * queue.value.length);
      if (idx === currentIndex.value) idx = (idx + 1) % queue.value.length;
      pendingShuffleNext = consumeShuffle ? null : idx;
      return idx;
    }
    pendingShuffleNext = null;
    return (currentIndex.value + 1) % queue.value.length;
  }

  function warmUpNextTrack(nearEnd = false) {
    if (mode.value === "repeat_one" || queue.value.length <= 1) return;
    const cur = currentTrack.value;
    const nextIdx = resolveNextIndex(false);
    if (!cur || nextIdx < 0 || nextIdx === currentIndex.value) return;
    const nxt = queue.value[nextIdx];
    if (!nxt || nxt.local_id || !nxt.song_id) return;
    const key = `${cur.uid}->${nxt.uid}`;

    if (warmState.key !== key) {
      warmState = { key, status: "idle", succeededAt: 0, attempts: 0 };
    }
    if (warmState.status === "in_flight") return;
    if (warmState.status === "succeeded") {
      if (Date.now() - warmState.succeededAt < WARM_TTL_MS) return;
      // Expired on a long track -> allow fresh pre-warm near end
      warmState.attempts = 0;
    } else if (warmState.status === "failed") {
      if (!nearEnd || warmState.attempts >= MAX_WARM_ATTEMPTS) return;
    }

    warmState.status = "in_flight";
    warmState.attempts += 1;

    const qs = new URLSearchParams({
      quality: nxt.quality || "320k",
      title: nxt.title,
      artist: nxt.artist,
      album: nxt.album || "",
      duration_ms: String(nxt.duration_ms || 0),
      version_tag: nxt.version_tag || "",
    });
    api
      .post(`/api/stream/${nxt.source || "kw"}/${nxt.song_id}/warm?${qs.toString()}`)
      .then((res: any) => {
        if (warmState.key !== key) return;
        if (res && res.ok !== false) {
          warmState.status = "succeeded";
          warmState.succeededAt = Date.now();
        } else {
          warmState.status = "failed";
        }
      })
      .catch(() => {
        if (warmState.key !== key) return;
        warmState.status = "failed";
      });
  }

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

  async function loadLyrics(tr: PlayableTrack, reqId: number) {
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
      if (reqId !== playbackRequestId) return;
      lyricLines.value = parseLrc(res.lyric || "");
    } catch {
      if (reqId !== playbackRequestId) return;
      lyricLines.value = [];
    } finally {
      if (reqId === playbackRequestId) {
        lyricLoading.value = false;
      }
    }
  }

  async function playAt(index: number, isAutoSkip = false) {
    if (index < 0 || index >= queue.value.length) return;
    const reqId = ++playbackRequestId;
    if (errorSkipTimer !== undefined) {
      window.clearTimeout(errorSkipTimer);
      errorSkipTimer = undefined;
    }
    if (!isAutoSkip) {
      consecutiveErrors = 0;
    }
    pendingShuffleNext = null;
    resetWarmState();
    currentIndex.value = index;
    const tr = queue.value[index];
    errorMsg.value = "";
    currentTime.value = 0;
    duration.value = (tr.duration_ms || 0) / 1000;
    persistState();
    updateMediaSessionMetadata(tr);

    // Keep src assignment + play() synchronous for iOS/Android background continuation
    audio.src = buildAudioUrl(tr);
    const playPromise = audio.play();
    loadLyrics(tr, reqId);
    try {
      await playPromise;
      if (reqId !== playbackRequestId) return;
      playing.value = true;
      updateMediaSessionPlaybackState("playing");
      warmUpNextTrack(false);
    } catch (e: any) {
      if (reqId !== playbackRequestId) return;
      playing.value = false;
      updateMediaSessionPlaybackState("paused");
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
    pendingShuffleNext = null;
    resetWarmState();
    persistState();
    if (playing.value) warmUpNextTrack(false);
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

  function next(isAutoSkip = false) {
    if (!queue.value.length) return;
    const nextIdx = resolveNextIndex(true);
    if (nextIdx >= 0) {
      playAt(nextIdx, isAutoSkip);
    }
  }

  function prev() {
    if (!queue.value.length) return;
    playAt((currentIndex.value - 1 + queue.value.length) % queue.value.length);
  }

  function seek(sec: number) {
    if (!isNaN(sec) && isFinite(sec)) {
      const clamped = isFinite(audio.duration) && audio.duration > 0 ? Math.max(0, Math.min(sec, audio.duration)) : Math.max(0, sec);
      audio.currentTime = clamped;
      currentTime.value = clamped;
      updateMediaSessionPosition(true);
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
    pendingShuffleNext = null;
    resetWarmState();
    if (playing.value) warmUpNextTrack(false);
  }

  function removeFromQueue(idx: number) {
    if (idx < 0 || idx >= queue.value.length) return;
    queue.value.splice(idx, 1);
    pendingShuffleNext = null;
    resetWarmState();
    if (idx < currentIndex.value) currentIndex.value--;
    else if (idx === currentIndex.value) {
      if (queue.value.length) playAt(Math.min(idx, queue.value.length - 1));
      else {
        playbackRequestId += 1;
        if (errorSkipTimer !== undefined) {
          window.clearTimeout(errorSkipTimer);
          errorSkipTimer = undefined;
        }
        audio.pause();
        playing.value = false;
        currentIndex.value = -1;
        lyricLines.value = [];
        lyricLoading.value = false;
        errorMsg.value = "";
        updateMediaSessionMetadata(null);
        updateMediaSessionPlaybackState("none");
      }
    }
    persistState();
  }

  audio.addEventListener("timeupdate", () => {
    currentTime.value = audio.currentTime;
    updateMediaSessionPosition(false);
    // Re-trigger pre-warm near track end (covers long tracks >8m or if initial warm failed, P2-11)
    if (isFinite(audio.duration) && audio.duration > 30 && audio.duration - audio.currentTime <= 25) {
      warmUpNextTrack(true);
    }
  });
  audio.addEventListener("loadedmetadata", () => {
    duration.value = audio.duration || 0;
    updateMediaSessionPosition(true);
  });
  audio.addEventListener("durationchange", () => {
    if (isFinite(audio.duration) && audio.duration > 0) {
      duration.value = audio.duration;
      updateMediaSessionPosition(true);
    }
  });
  audio.addEventListener("play", () => {
    playing.value = true;
    updateMediaSessionPlaybackState("playing");
    updateMediaSessionPosition(true);
  });
  audio.addEventListener("playing", () => {
    playing.value = true;
    consecutiveErrors = 0;
    errorMsg.value = "";
    updateMediaSessionPlaybackState("playing");
    updateMediaSessionPosition(true);
    warmUpNextTrack();
  });
  audio.addEventListener("pause", () => {
    if (!audio.ended) {
      playing.value = false;
      updateMediaSessionPlaybackState("paused");
      updateMediaSessionPosition(true);
    }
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
    if (!audio.src || !currentTrack.value) return;
    consecutiveErrors += 1;
    if (queue.value.length > 1 && consecutiveErrors <= MAX_CONSECUTIVE_ERRORS) {
      errorMsg.value = "当前音频加载失败，正在自动切换下一首...";
      if (errorSkipTimer !== undefined) window.clearTimeout(errorSkipTimer);
      errorSkipTimer = window.setTimeout(() => {
        errorSkipTimer = undefined;
        next(true);
      }, 400);
    } else {
      playing.value = false;
      updateMediaSessionPlaybackState("paused");
      errorMsg.value = "连续多首音频加载失败，请检查网络或切换其他版本";
      consecutiveErrors = 0;
    }
  });

  // Register Media Session lock-screen & Bluetooth headphone controls
  if (typeof navigator !== "undefined" && "mediaSession" in navigator) {
    const bindAction = (action: MediaSessionAction, handler: MediaSessionActionHandler) => {
      try {
        navigator.mediaSession.setActionHandler(action, handler);
      } catch {
        // Ignore unsupported actions on older browsers
      }
    };
    bindAction("play", () => {
      if (!audio.src && currentTrack.value) {
        playAt(currentIndex.value);
      } else {
        audio.play().catch(() => {});
      }
    });
    bindAction("pause", () => {
      audio.pause();
    });
    bindAction("previoustrack", () => prev());
    bindAction("nexttrack", () => next());
    bindAction("seekto", (details) => {
      if (typeof details.seekTime === "number") {
        seek(details.seekTime);
      }
    });
    bindAction("seekbackward", (details) => {
      seek(audio.currentTime - (details.seekOffset || 10));
    });
    bindAction("seekforward", (details) => {
      seek(audio.currentTime + (details.seekOffset || 10));
    });
  }

  // Sync UI state when returning from mobile background/lock-screen
  if (typeof document !== "undefined") {
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible") {
        playing.value = !audio.paused && !audio.ended;
        currentTime.value = audio.currentTime || 0;
        if (isFinite(audio.duration) && audio.duration > 0) {
          duration.value = audio.duration;
        }
        updateMediaSessionMetadata(currentTrack.value);
        updateMediaSessionPlaybackState(playing.value ? "playing" : currentTrack.value ? "paused" : "none");
        updateMediaSessionPosition(true);
      }
    });
  }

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
