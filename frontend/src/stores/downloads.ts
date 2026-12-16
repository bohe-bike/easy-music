import { defineStore } from "pinia";
import { ref, computed } from "vue";
import { api, type DownloadTask } from "../api/client";

export const useDownloadsStore = defineStore("downloads", () => {
  const items = ref<DownloadTask[]>([]);
  const totalSpeedBps = ref(0);
  const lastSeq = ref(0);
  const scanState = ref({ running: false, discovered: 0, processed: 0, error: "" });
  let es: EventSource | null = null;

  const activeCount = computed(() =>
    items.value.filter((t) => ["waiting", "downloading", "tagging"].includes(t.status)).length
  );
  const attentionCount = computed(() =>
    items.value.filter((t) => ["failed", "needs_review", "completed_no_lyric"].includes(t.status)).length
  );

  async function fetchSnapshot() {
    try {
      const res = await api.get<{ seq: number; total_speed_bps: number; items: DownloadTask[] }>("/api/downloads");
      items.value = res.items || [];
      totalSpeedBps.value = res.total_speed_bps || 0;
      lastSeq.value = res.seq || 0;
    } catch {
      // ignore if unauthenticated
    }
  }

  function upsertTask(task: DownloadTask) {
    const idx = items.value.findIndex((x) => x.id === task.id);
    if (idx >= 0) {
      items.value[idx] = task;
    } else {
      items.value.unshift(task);
    }
    totalSpeedBps.value = items.value.reduce((acc, t) => acc + (t.status === "downloading" ? t.speed_bps || 0 : 0), 0);
  }

  function connectSSE() {
    disconnectSSE();
    const url = api.withTokenQuery(`/api/events?last_seq=${lastSeq.value}`);
    es = new EventSource(url);

    es.addEventListener("snapshot_required", () => {
      fetchSnapshot();
    });
    es.addEventListener("task_update", (ev: MessageEvent) => {
      if (ev.lastEventId) lastSeq.value = Math.max(lastSeq.value, Number(ev.lastEventId));
      try {
        upsertTask(JSON.parse(ev.data));
      } catch {
        // ignore
      }
    });
    es.addEventListener("task_progress", (ev: MessageEvent) => {
      if (ev.lastEventId) lastSeq.value = Math.max(lastSeq.value, Number(ev.lastEventId));
      try {
        upsertTask(JSON.parse(ev.data));
      } catch {
        // ignore
      }
    });
    es.addEventListener("library_scan", (ev: MessageEvent) => {
      try {
        scanState.value = { ...scanState.value, ...JSON.parse(ev.data) };
      } catch {
        // ignore
      }
    });
    es.addEventListener("heartbeat", (ev: MessageEvent) => {
      try {
        const d = JSON.parse(ev.data);
        if (typeof d.total_speed_bps === "number") totalSpeedBps.value = d.total_speed_bps;
      } catch {
        // ignore
      }
    });
    es.onerror = () => {
      // Browser auto-reconnects; refresh snapshot after short delay
      setTimeout(() => {
        if (es && es.readyState === EventSource.OPEN) fetchSnapshot();
      }, 2000);
    };
  }

  function disconnectSSE() {
    if (es) {
      es.close();
      es = null;
    }
  }

  async function enqueueTrack(payload: Record<string, any>) {
    const res = await api.post("/api/downloads", payload);
    if (res.task) upsertTask(res.task);
    return res;
  }

  return {
    items,
    totalSpeedBps,
    activeCount,
    attentionCount,
    scanState,
    fetchSnapshot,
    connectSSE,
    disconnectSSE,
    enqueueTrack,
  };
});
