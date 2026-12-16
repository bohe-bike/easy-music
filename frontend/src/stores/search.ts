import { defineStore } from "pinia";
import { ref } from "vue";
import { api } from "../api/client";

const HISTORY_KEY = "easy_music_search_history_v1";

export const useSearchStore = defineStore("search", () => {
  const keyword = ref("");
  const activeSource = ref("kw");
  const activeKind = ref<"song" | "artist" | "album">("song");
  const page = ref(1);
  const pageSize = 20;
  const total = ref(0);
  const hasMore = ref(false);
  const results = ref<any[]>([]);
  const loading = ref(false);
  const errorMsg = ref("");
  const recentKeywords = ref<string[]>([]);

  try {
    const saved = localStorage.getItem(HISTORY_KEY);
    if (saved) {
      const arr = JSON.parse(saved);
      if (Array.isArray(arr)) recentKeywords.value = arr.slice(0, 10);
    }
  } catch {
    // ignore
  }

  function recordHistory(q: string) {
    const clean = q.trim();
    if (!clean) return;
    recentKeywords.value = [clean, ...recentKeywords.value.filter((x) => x !== clean)].slice(0, 10);
    try {
      localStorage.setItem(HISTORY_KEY, JSON.stringify(recentKeywords.value));
    } catch {
      // ignore
    }
  }

  function clearHistory() {
    recentKeywords.value = [];
    try {
      localStorage.removeItem(HISTORY_KEY);
    } catch {
      // ignore
    }
  }

  async function runSearch(p = 1) {
    const q = keyword.value.trim();
    if (!q) return;
    loading.value = true;
    errorMsg.value = "";
    page.value = p;
    recordHistory(q);
    try {
      const res = await api.get(
        `/api/search?q=${encodeURIComponent(q)}&source=${activeSource.value}&kind=${activeKind.value}&page=${p}&page_size=${pageSize}`
      );
      results.value = res.items || [];
      total.value = res.total || 0;
      hasMore.value = Boolean(res.has_more ?? page.value * pageSize < total.value);
    } catch (e: any) {
      errorMsg.value = e?.message || "搜索失败";
      results.value = [];
      hasMore.value = false;
    } finally {
      loading.value = false;
    }
  }

  return {
    keyword,
    activeSource,
    activeKind,
    page,
    pageSize,
    total,
    hasMore,
    results,
    loading,
    errorMsg,
    recentKeywords,
    runSearch,
    clearHistory,
  };
});
