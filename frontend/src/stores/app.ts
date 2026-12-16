import { defineStore } from "pinia";
import { ref } from "vue";
import { api, type SourceSummary } from "../api/client";

export interface ToastItem {
  id: number;
  message: string;
  type: "info" | "success" | "warning" | "error";
  actionLabel?: string;
  onAction?: () => void;
}

export const useAppStore = defineStore("app", () => {
  const authEnabled = ref(false);
  const authenticated = ref(true);
  const authChecked = ref(false);
  const version = ref("1.0.0");
  const theme = ref<"dark" | "light">((localStorage.getItem("easy_music_theme") as "dark" | "light") || "dark");
  const sources = ref<SourceSummary[]>([]);
  const toasts = ref<ToastItem[]>([]);
  let toastSeq = 0;

  function applyTheme(t: "dark" | "light") {
    theme.value = t;
    document.documentElement.setAttribute("data-theme", t);
    localStorage.setItem("easy_music_theme", t);
  }
  applyTheme(theme.value);

  function notify(
    message: string,
    type: ToastItem["type"] = "info",
    action?: { label: string; handler: () => void }
  ) {
    const id = ++toastSeq;
    toasts.value.push({ id, message, type, actionLabel: action?.label, onAction: action?.handler });
    setTimeout(() => {
      toasts.value = toasts.value.filter((x) => x.id !== id);
    }, action ? 6000 : 3500);
  }

  function dismissToast(id: number) {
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
    applyTheme,
    notify,
    dismissToast,
    checkAuth,
    fetchSources,
  };
});
