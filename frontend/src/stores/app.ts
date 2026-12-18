import { defineStore } from "pinia";
import { computed, ref } from "vue";
import { api, type SourceSummary } from "../api/client";

export type ResolvedTheme = "dark" | "light";
export type ThemeMode = "schedule" | "system" | "light" | "dark";

export interface ThemeSchedule {
  dayStart: string; // "HH:MM", e.g. "07:00"
  nightStart: string; // "HH:MM", e.g. "19:00"
}

export interface ToastItem {
  id: number;
  message: string;
  type: "info" | "success" | "warning" | "error";
  actionLabel?: string;
  onAction?: () => void;
  durationMs: number;
}

export const DEFAULT_THEME_SCHEDULE: ThemeSchedule = {
  dayStart: "07:00",
  nightStart: "19:00",
};

const STORAGE_KEY_MODE = "easy_music_theme_mode";
const STORAGE_KEY_SCHEDULE = "easy_music_theme_schedule";
const STORAGE_KEY_LEGACY = "easy_music_theme";
const THEME_COLORS: Record<ResolvedTheme, string> = {
  dark: "#070a12",
  light: "#eef2fb",
};

const TIME_RE = /^([01]\d|2[0-3]):([0-5]\d)$/;

function isValidTime(value: unknown): value is string {
  return typeof value === "string" && TIME_RE.test(value);
}

function parseTimeToMinutes(hhmm: string): number {
  const [h, m] = hhmm.split(":").map(Number);
  return h * 60 + m;
}

function resolveScheduledTheme(schedule: ThemeSchedule, now = new Date()): ResolvedTheme {
  const dayMin = parseTimeToMinutes(schedule.dayStart);
  const nightMin = parseTimeToMinutes(schedule.nightStart);
  if (dayMin === nightMin) return "light";
  const curMin = now.getHours() * 60 + now.getMinutes();
  if (dayMin < nightMin) {
    return curMin >= dayMin && curMin < nightMin ? "light" : "dark";
  }
  // Inverted schedule (e.g. day starts 19:00, night starts 07:00)
  return curMin >= dayMin || curMin < nightMin ? "light" : "dark";
}

function msUntilNextScheduleBoundary(schedule: ThemeSchedule, now = new Date()): number {
  const dayMin = parseTimeToMinutes(schedule.dayStart);
  const nightMin = parseTimeToMinutes(schedule.nightStart);
  if (dayMin === nightMin) return 60 * 60 * 1000;

  const curTotalMs =
    ((now.getHours() * 60 + now.getMinutes()) * 60 + now.getSeconds()) * 1000 + now.getMilliseconds();
  const fullDayMs = 24 * 60 * 60 * 1000;

  const candidates = [dayMin * 60 * 1000, nightMin * 60 * 1000].map((targetMs) => {
    const delta = targetMs - curTotalMs;
    return delta > 500 ? delta : delta + fullDayMs;
  });

  // Add a small 250ms buffer so Date() has definitely crossed the minute mark
  return Math.min(...candidates) + 250;
}

function readStoredSchedule(): ThemeSchedule {
  try {
    const raw = localStorage.getItem(STORAGE_KEY_SCHEDULE);
    if (!raw) return { ...DEFAULT_THEME_SCHEDULE };
    const parsed = JSON.parse(raw);
    return {
      dayStart: isValidTime(parsed?.dayStart) ? parsed.dayStart : DEFAULT_THEME_SCHEDULE.dayStart,
      nightStart: isValidTime(parsed?.nightStart) ? parsed.nightStart : DEFAULT_THEME_SCHEDULE.nightStart,
    };
  } catch {
    return { ...DEFAULT_THEME_SCHEDULE };
  }
}

function readStoredMode(): ThemeMode {
  try {
    const stored = localStorage.getItem(STORAGE_KEY_MODE);
    if (stored === "schedule" || stored === "system" || stored === "light" || stored === "dark") {
      return stored;
    }
    const legacy = localStorage.getItem(STORAGE_KEY_LEGACY);
    if (legacy === "light" || legacy === "dark") {
      return legacy;
    }
  } catch {
    // Ignore storage access errors
  }
  return "schedule";
}

export const useAppStore = defineStore("app", () => {
  const authEnabled = ref(false);
  const authenticated = ref(true);
  const authChecked = ref(false);
  const version = ref("1.0.0");

  const darkMedia =
    typeof window !== "undefined" && typeof window.matchMedia === "function"
      ? window.matchMedia("(prefers-color-scheme: dark)")
      : null;

  const systemPrefersDark = ref<boolean>(darkMedia ? darkMedia.matches : true);
  const themeMode = ref<ThemeMode>(readStoredMode());
  const themeSchedule = ref<ThemeSchedule>(readStoredSchedule());
  const theme = ref<ResolvedTheme>("dark");

  const sources = ref<SourceSummary[]>([]);
  const toasts = ref<ToastItem[]>([]);
  const liveAnnouncement = ref("");
  let toastSeq = 0;
  const toastTimers = new Map<number, number>();
  let scheduleTimer: number | null = null;
  let transitionTimer: number | null = null;

  const nextScheduleSwitchText = computed(() => {
    const s = themeSchedule.value;
    if (s.dayStart === s.nightStart) return "白天与黑夜时间相同，当前保持白天";
    const resolved = resolveScheduledTheme(s);
    return resolved === "light"
      ? `当前白天 · 将在 ${s.nightStart} 自动切换黑夜`
      : `当前黑夜 · 将在 ${s.dayStart} 自动切换白天`;
  });

  function clearScheduleTimer() {
    if (scheduleTimer !== null) {
      window.clearTimeout(scheduleTimer);
      scheduleTimer = null;
    }
  }

  function triggerSmoothThemeTransition() {
    if (typeof document === "undefined") return;
    if (typeof window !== "undefined" && window.matchMedia?.("(prefers-reduced-motion: reduce)").matches) {
      return;
    }
    const root = document.documentElement;
    root.classList.add("theme-transition");
    if (transitionTimer !== null) window.clearTimeout(transitionTimer);
    transitionTimer = window.setTimeout(() => {
      root.classList.remove("theme-transition");
      transitionTimer = null;
    }, 340);
  }

  function computeResolvedTheme(mode: ThemeMode): ResolvedTheme {
    if (mode === "light" || mode === "dark") return mode;
    if (mode === "system") return systemPrefersDark.value ? "dark" : "light";
    return resolveScheduledTheme(themeSchedule.value);
  }

  function syncDocumentTheme(resolved: ResolvedTheme, mode: ThemeMode, animate = false) {
    const changed = theme.value !== resolved;
    theme.value = resolved;
    if (typeof document === "undefined") return;

    if (animate && changed) {
      triggerSmoothThemeTransition();
    }

    document.documentElement.setAttribute("data-theme", resolved);

    const csMeta = document.querySelector<HTMLMetaElement>('meta[name="color-scheme"]');
    if (csMeta) {
      csMeta.content = mode === "system" ? "light dark" : resolved;
    }
    const tcMeta = document.querySelector<HTMLMetaElement>('meta[name="theme-color"]');
    if (tcMeta) {
      tcMeta.content = THEME_COLORS[resolved];
    }
  }

  function armScheduleTimer() {
    clearScheduleTimer();
    if (themeMode.value !== "schedule" || typeof window === "undefined") return;
    const waitMs = msUntilNextScheduleBoundary(themeSchedule.value);
    scheduleTimer = window.setTimeout(() => {
      syncDocumentTheme(computeResolvedTheme("schedule"), "schedule", true);
      armScheduleTimer();
    }, waitMs);
  }

  function persistThemePrefs() {
    try {
      localStorage.setItem(STORAGE_KEY_MODE, themeMode.value);
      localStorage.setItem(STORAGE_KEY_SCHEDULE, JSON.stringify(themeSchedule.value));
      if (themeMode.value === "light" || themeMode.value === "dark") {
        localStorage.setItem(STORAGE_KEY_LEGACY, themeMode.value);
      } else {
        localStorage.removeItem(STORAGE_KEY_LEGACY);
      }
    } catch {
      // Theme still applies to current page even if persistence is blocked
    }
  }

  function setThemeMode(mode: ThemeMode, options?: { animate?: boolean; persist?: boolean }) {
    themeMode.value = mode;
    const resolved = computeResolvedTheme(mode);
    syncDocumentTheme(resolved, mode, options?.animate ?? true);
    if (options?.persist !== false) {
      persistThemePrefs();
    }
    armScheduleTimer();
  }

  function setThemeSchedule(dayStart: string, nightStart: string) {
    const next: ThemeSchedule = {
      dayStart: isValidTime(dayStart) ? dayStart : themeSchedule.value.dayStart,
      nightStart: isValidTime(nightStart) ? nightStart : themeSchedule.value.nightStart,
    };
    themeSchedule.value = next;
    persistThemePrefs();
    if (themeMode.value === "schedule") {
      syncDocumentTheme(computeResolvedTheme("schedule"), "schedule", true);
      armScheduleTimer();
    }
  }

  function resetThemeSchedule() {
    setThemeSchedule(DEFAULT_THEME_SCHEDULE.dayStart, DEFAULT_THEME_SCHEDULE.nightStart);
  }

  // Backward-compatible helper for explicit dark/light calls
  function applyTheme(t: ResolvedTheme) {
    setThemeMode(t, { animate: true, persist: true });
  }

  // Initial sync (no animation on startup to prevent flash)
  syncDocumentTheme(computeResolvedTheme(themeMode.value), themeMode.value, false);
  armScheduleTimer();

  // Keep synced with OS preference changes, tab visibility wakeups, and cross-tab storage updates
  if (typeof window !== "undefined") {
    darkMedia?.addEventListener?.("change", (e) => {
      systemPrefersDark.value = e.matches;
      if (themeMode.value === "system") {
        syncDocumentTheme(computeResolvedTheme("system"), "system", true);
      }
    });

    const resyncOnWake = () => {
      if (document.visibilityState === "hidden") return;
      if (darkMedia) systemPrefersDark.value = darkMedia.matches;
      if (themeMode.value === "schedule" || themeMode.value === "system") {
        syncDocumentTheme(computeResolvedTheme(themeMode.value), themeMode.value, true);
        armScheduleTimer();
      }
    };
    document.addEventListener("visibilitychange", resyncOnWake);
    window.addEventListener("focus", resyncOnWake);

    window.addEventListener("storage", (e) => {
      if (
        e.key === STORAGE_KEY_MODE ||
        e.key === STORAGE_KEY_SCHEDULE ||
        e.key === STORAGE_KEY_LEGACY ||
        e.key === null
      ) {
        themeSchedule.value = readStoredSchedule();
        const nextMode = readStoredMode();
        themeMode.value = nextMode;
        syncDocumentTheme(computeResolvedTheme(nextMode), nextMode, true);
        armScheduleTimer();
      }
    });
  }

  function scheduleToastDismiss(id: number, delayMs: number) {
    const existing = toastTimers.get(id);
    if (existing !== undefined) window.clearTimeout(existing);
    const handle = window.setTimeout(() => {
      dismissToast(id);
    }, delayMs);
    toastTimers.set(id, handle);
  }

  function announceToast(message: string, hasAction: boolean) {
    const text = hasAction ? `${message}，包含可用操作` : message;
    const doc = document as Document & { ariaNotify?: (msg: string, opts?: { priority?: string }) => void };
    if (typeof doc.ariaNotify === "function") {
      try {
        doc.ariaNotify(text, { priority: "normal" });
        return;
      } catch {
        // Fallback to live region below
      }
    }
    liveAnnouncement.value = "";
    window.requestAnimationFrame(() => {
      liveAnnouncement.value = text;
    });
  }

  function notify(
    message: string,
    type: ToastItem["type"] = "info",
    action?: { label: string; handler: () => void }
  ) {
    const id = ++toastSeq;
    const durationMs = action ? 6000 : 3500;
    toasts.value.push({ id, message, type, actionLabel: action?.label, onAction: action?.handler, durationMs });
    scheduleToastDismiss(id, durationMs);
    announceToast(message, Boolean(action));
  }

  function pauseToast(id: number) {
    const existing = toastTimers.get(id);
    if (existing !== undefined) {
      window.clearTimeout(existing);
      toastTimers.delete(id);
    }
  }

  function resumeToast(id: number) {
    const item = toasts.value.find((x) => x.id === id);
    if (!item) return;
    scheduleToastDismiss(id, Math.min(item.durationMs, 2500));
  }

  function dismissToast(id: number) {
    pauseToast(id);
    toasts.value = toasts.value.filter((x) => x.id !== id);
  }

  async function checkAuth() {
    try {
      const res = await api.get("/api/auth/status");
      authEnabled.value = Boolean(res.auth_enabled);
      authenticated.value = Boolean(res.authenticated);
      version.value = res.version || "1.0.0";
    } catch {
      authenticated.value = true;
    } finally {
      authChecked.value = true;
    }
  }

  async function fetchSources() {
    try {
      const res = await api.get<{ sources: SourceSummary[] }>("/api/sources");
      sources.value = res.sources || [];
    } catch {
      // ignore
    }
  }

  return {
    authEnabled,
    authenticated,
    authChecked,
    version,
    theme,
    themeMode,
    themeSchedule,
    systemPrefersDark,
    nextScheduleSwitchText,
    sources,
    toasts,
    liveAnnouncement,
    applyTheme,
    setThemeMode,
    setThemeSchedule,
    resetThemeSchedule,
    notify,
    pauseToast,
    resumeToast,
    dismissToast,
    checkAuth,
    fetchSources,
  };
});
