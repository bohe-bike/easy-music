import { defineStore } from "pinia";
import { ref } from "vue";
import { api, type SourceSummary } from "../api/client";

export interface ToastItem {
  id: number;
  message: string;
  type: "info" | "success" | "warning" | "error";
  actionLabel?: string;
  onAction?: () => void;
  durationMs: number;
}

export const useAppStore = defineStore("app", () => {
  const authEnabled = ref(false);
  const authenticated = ref(true);
  const authChecked = ref(false);
  const version = ref("1.0.0");
  const theme = ref<"dark" | "light">((localStorage.getItem("easy_music_theme") as "dark" | "light") || "dark");
  const sources = ref<SourceSummary[]>([]);
  const toasts = ref<ToastItem[]>([]);
  const liveAnnouncement = ref("");
  let toastSeq = 0;
  const toastTimers = new Map<number, number>();

  function applyTheme(t: "dark" | "light") {
    theme.value = t;
    document.documentElement.setAttribute("data-theme", t);
    localStorage.setItem("easy_music_theme", t);
  }
  applyTheme(theme.value);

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
    sources,
    toasts,
    liveAnnouncement,
    applyTheme,
    notify,
    pauseToast,
    resumeToast,
    dismissToast,
    checkAuth,
    fetchSources,
  };
});
