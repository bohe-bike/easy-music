<template>
  <div class="space-y-5">
    <!-- Source Pills & Kind Tabs -->
    <div class="flex flex-wrap items-center justify-between gap-3">
      <div class="flex flex-wrap items-center gap-2">
        <button
          v-for="s in enabledSources"
          :key="s.name"
          @click="
            search.activeSource = s.name;
            if (search.keyword.trim()) search.runSearch(1);
          "
          class="px-3.5 py-1.5 rounded-xl text-xs font-medium inline-flex items-center gap-2 transition-colors"
          :style="
            search.activeSource === s.name
              ? { background: 'var(--accent-soft)', color: 'var(--accent)', border: '1px solid var(--accent)' }
              : { background: 'var(--bg-panel)', color: 'var(--text-secondary)', border: '1px solid var(--border-subtle)' }
          "
        >
          <span
            class="w-2 h-2 rounded-full"
            :style="{
              background:
                s.status === 'healthy'
                  ? 'var(--accent)'
                  : s.status === 'degraded'
                  ? 'var(--amber)'
                  : s.status === 'offline'
                  ? 'var(--danger)'
                  : 'var(--text-muted)',
            }"
          />
          <span>{{ s.display_name }}</span>
        </button>
      </div>

      <div class="flex items-center gap-1 p-1 rounded-xl" style="background: var(--bg-panel); border: 1px solid var(--border-subtle)">
        <button
          v-for="k in kinds"
          :key="k.id"
          @click="
            search.activeKind = k.id;
            if (search.keyword.trim()) search.runSearch(1);
          "
          class="px-3 py-1 rounded-lg text-xs font-medium"
          :style="
            search.activeKind === k.id
              ? { background: 'var(--accent-soft)', color: 'var(--accent)' }
              : { color: 'var(--text-secondary)' }
          "
        >
          {{ k.label }}
        </button>
      </div>
    </div>

    <!-- Local Search Input -->
    <form @submit.prevent="search.runSearch(1)" class="flex gap-2.5">
      <input
        v-model="search.keyword"
        type="text"
        placeholder="输入歌曲、歌手或专辑名..."
        class="em-input flex-1 px-4 py-2.5 rounded-xl text-sm outline-none"
        style="background: var(--bg-panel); border: 1px solid var(--border-subtle); color: var(--text-primary)"
      />
      <button type="submit" class="btn-primary px-5 py-2.5 text-sm" :disabled="search.loading || !search.keyword.trim()">
        {{ search.loading ? "搜索中..." : "搜索" }}
      </button>
    </form>

    <!-- Recent Search History Pills -->
    <div v-if="search.recentKeywords.length" class="flex flex-wrap items-center gap-2 text-xs">
      <span style="color: var(--text-muted)">最近搜索：</span>
      <button
        v-for="kw in search.recentKeywords"
        :key="kw"
        @click="
          search.keyword = kw;
          search.runSearch(1);
        "
        class="px-2.5 py-1 rounded-lg transition-colors hover:bg-white/10"
        style="background: var(--bg-panel); color: var(--text-secondary); border: 1px solid var(--border-subtle)"
      >
        {{ kw }}
      </button>
      <button @click="search.clearHistory()" class="ml-1 text-[11px] hover:underline" style="color: var(--text-muted)">
        清空
      </button>
    </div>

    <!-- Error -->
    <div v-if="search.errorMsg" class="panel p-4 text-sm" style="border-color: var(--danger); color: var(--danger)">
      {{ search.errorMsg }}
    </div>

    <!-- Songs List -->
    <div v-if="search.activeKind === 'song' && search.results.length" class="panel divide-y overflow-hidden">
      <div
        v-for="item in search.results"
        :key="`${item.source}:${item.song_id}`"
        class="track-row px-4 py-3 flex items-center gap-3.5"
        :class="{ 'track-row--playing': player.currentTrack?.uid === `${item.source}:${item.song_id}` }"
      >
        <button
          @click="playSong(item)"
          class="relative w-12 h-12 rounded-xl overflow-hidden shrink-0 group flex items-center justify-center"
          style="background: var(--bg-elevated)"
        >
          <img v-if="item.cover_url" :src="item.cover_url" class="w-full h-full object-cover transition-transform duration-300 group-hover:scale-105" />
          <Music2 v-else class="w-5 h-5" style="color: var(--text-muted)" />
          <div class="absolute inset-0 bg-black/50 opacity-0 group-hover:opacity-100 flex items-center justify-center transition-opacity">
            <Play class="w-5 h-5 text-white ml-0.5" />
          </div>
        </button>

        <div class="min-w-0 flex-1">
          <div class="flex items-center gap-2">
            <span
              class="text-sm font-semibold truncate"
              :style="player.currentTrack?.uid === `${item.source}:${item.song_id}` ? { color: 'var(--accent)' } : {}"
            >
              {{ item.title }}
            </span>
            <span
              v-if="player.currentTrack?.uid === `${item.source}:${item.song_id}` && player.playing"
              class="eq"
              aria-hidden="true"
            >
              <span /><span /><span />
            </span>
            <span
              v-if="item.version_tag"
              class="px-1.5 py-0.5 rounded text-[10px]"
              style="background: var(--amber-soft); color: var(--amber)"
            >
              {{ item.version_tag }}
            </span>
            <span
              v-if="item.in_library"
              class="px-1.5 py-0.5 rounded text-[10px]"
              style="background: var(--accent-soft); color: var(--accent)"
            >
              已在库
            </span>
          </div>
          <div class="text-xs truncate mt-0.5" style="color: var(--text-secondary)">
            {{ item.artist }}<span v-if="item.album"> · {{ item.album }}</span>
          </div>
        </div>

        <div class="hidden sm:flex items-center gap-1.5 shrink-0">
          <span
            v-if="item.qualities?.includes('flac')"
            class="px-1.5 py-0.5 rounded text-[10px] font-semibold"
            style="background: var(--amber-soft); color: var(--amber)"
          >
            SQ FLAC
          </span>
          <span
            v-else-if="item.qualities?.includes('320k')"
            class="px-1.5 py-0.5 rounded text-[10px]"
            style="background: var(--bg-elevated); color: var(--text-secondary)"
          >
            HQ 320K
          </span>
          <span
            v-else-if="!item.qualities?.length"
            class="px-1.5 py-0.5 rounded text-[10px]"
            style="background: var(--bg-elevated); color: var(--text-muted)"
          >
            音质待解析
          </span>
        </div>

        <span class="hidden md:inline text-xs tabular-nums shrink-0" style="color: var(--text-muted)">
          {{ formatDuration(item.duration_ms) }}
        </span>

        <div class="flex items-center gap-1 shrink-0">
          <button
            @click="addToQueue(item)"
            class="p-2 rounded-lg hover:bg-white/10"
            style="color: var(--text-muted)"
            title="加入播放队列"
          >
            <ListPlus class="w-4 h-4" />
          </button>
          <button
            @click="downloadSong(item)"
            class="btn-primary px-3 py-1.5 text-xs inline-flex items-center gap-1"
            title="按默认策略一键下载"
          >
            <Download class="w-3.5 h-3.5" />
            <span>下载</span>
          </button>
        </div>
      </div>
    </div>

    <!-- Artists Grid -->
    <div v-else-if="search.activeKind === 'artist' && search.results.length" class="grid grid-cols-2 sm:grid-cols-3 md:grid-cols-4 gap-4">
      <button
        v-for="ar in search.results"
        :key="ar.artist_id"
        @click="openArtist(ar)"
        class="panel p-4 text-left hover:bg-white/[0.04] transition-colors flex flex-col items-center text-center gap-3"
      >
        <img v-if="ar.cover_url" :src="ar.cover_url" class="w-20 h-20 rounded-full object-cover" />
        <div v-else class="w-20 h-20 rounded-full flex items-center justify-center" style="background: var(--bg-elevated)">
          <User class="w-8 h-8" style="color: var(--text-muted)" />
        </div>
        <div class="w-full">
          <div class="font-semibold text-sm truncate">{{ ar.name }}</div>
          <div class="text-xs mt-0.5" style="color: var(--text-muted)">{{ ar.album_count }} 张专辑</div>
        </div>
      </button>
    </div>

    <!-- Albums Grid -->
    <div v-else-if="search.activeKind === 'album' && search.results.length" class="grid grid-cols-2 sm:grid-cols-3 md:grid-cols-4 gap-4">
      <button
        v-for="al in search.results"
        :key="al.album_id"
        @click="openAlbum(al)"
        class="panel p-3.5 text-left hover:bg-white/[0.04] transition-colors space-y-2.5"
      >
        <img v-if="al.cover_url" :src="al.cover_url" class="w-full aspect-square rounded-xl object-cover" />
        <div v-else class="w-full aspect-square rounded-xl flex items-center justify-center" style="background: var(--bg-elevated)">
          <Disc class="w-10 h-10" style="color: var(--text-muted)" />
        </div>
        <div>
          <div class="font-semibold text-sm truncate">{{ al.name }}</div>
          <div class="text-xs truncate mt-0.5" style="color: var(--text-secondary)">{{ al.artist }}</div>
        </div>
      </button>
    </div>

    <!-- Pagination (supports hasMore when upstream total is unknown, #11) -->
    <div v-if="search.page > 1 || search.hasMore" class="flex items-center justify-center gap-3 pt-2">
      <button @click="search.runSearch(search.page - 1)" class="btn-ghost px-3 py-1.5 text-xs" :disabled="search.page <= 1">上一页</button>
      <span class="text-xs" style="color: var(--text-secondary)">
        第 {{ search.page }} 页<template v-if="search.activeSource !== 'ytmusic' && search.total > search.results.length"> · 共 {{ search.total }} 条</template>
      </span>
      <button
        @click="search.runSearch(search.page + 1)"
        class="btn-ghost px-3 py-1.5 text-xs"
        :disabled="!search.hasMore"
      >
        下一页
      </button>
    </div>

    <!-- Album / Artist Slide-over Drawer (z-[60], mobile safe-area padding) -->
    <div v-if="drawerOpen" class="fixed inset-0 z-[60] flex justify-end bg-black/70" @click.self="drawerOpen = false">
      <div
        class="w-full max-w-xl h-full overflow-y-auto p-5 sm:p-6 space-y-5"
        style="background: var(--bg-app); border-left: 1px solid var(--border-subtle); padding-bottom: calc(2rem + env(safe-area-inset-bottom))"
      >
        <div class="flex items-center justify-between">
          <div>
            <h2 class="text-lg font-bold">{{ drawerTitle }}</h2>
            <p class="text-xs" style="color: var(--text-secondary)">{{ drawerSubtitle }}</p>
          </div>
          <div class="flex items-center gap-2">
            <button v-if="drawerTracks.length" @click="downloadAllDrawer" class="btn-primary px-3.5 py-1.5 text-xs">
              下载全部 ({{ drawerTracks.length }})
            </button>
            <button @click="drawerOpen = false" class="p-1.5 rounded-lg btn-ghost">
              <X class="w-4 h-4" />
            </button>
          </div>
        </div>

        <div class="panel divide-y">
          <div v-for="tr in drawerTracks" :key="tr.song_id" class="px-3.5 py-2.5 flex items-center justify-between gap-3">
            <div class="min-w-0 flex-1">
              <div class="text-sm font-medium truncate">{{ tr.title }}</div>
              <div class="text-xs truncate" style="color: var(--text-secondary)">{{ tr.artist }} · {{ tr.album }}</div>
            </div>
            <div class="flex items-center gap-1.5 shrink-0">
              <button @click="playSong(tr)" class="p-1.5 rounded-lg hover:bg-white/10"><Play class="w-4 h-4" /></button>
              <button @click="downloadSong(tr)" class="p-1.5 rounded-lg hover:bg-white/10" style="color: var(--accent)">
                <Download class="w-4 h-4" />
              </button>
            </div>
          </div>
        </div>
        <div v-if="drawerArtistCtx && drawerHasMore" class="flex justify-center pt-1">
          <button
            @click="loadMoreArtistSongs"
            class="btn-ghost px-4 py-2 text-xs"
            :disabled="drawerLoadingMore"
          >
            {{ drawerLoadingMore ? "加载中..." : "加载更多曲目" }}
          </button>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue";
import { useRoute } from "vue-router";
import { Disc, Download, ListPlus, Music2, Play, User, X } from "lucide-vue-next";
import { api, formatDuration } from "../api/client";
import { useAppStore } from "../stores/app";
import { useDownloadsStore } from "../stores/downloads";
import { usePlayerStore } from "../stores/player";
import { useSearchStore } from "../stores/search";

const route = useRoute();
const app = useAppStore();
const player = usePlayerStore();
const downloads = useDownloadsStore();
const search = useSearchStore();

const drawerOpen = ref(false);
const drawerTitle = ref("");
const drawerSubtitle = ref("");
const drawerTracks = ref<any[]>([]);
const drawerArtistCtx = ref<{ source: string; artist_id: string } | null>(null);
const drawerPage = ref(1);
const drawerHasMore = ref(false);
const drawerLoadingMore = ref(false);

const kinds = [
  { id: "song" as const, label: "单曲" },
  { id: "artist" as const, label: "歌手" },
  { id: "album" as const, label: "专辑" },
];

const enabledSources = computed(() => app.sources.filter((s) => s.enabled));

function playSong(item: any) {
  player.playTrack({
    uid: `search:${item.source}:${item.song_id}`,
    title: item.title,
    artist: item.artist,
    album: item.album,
    cover_url: item.cover_url,
    duration_ms: item.duration_ms,
    source: item.source,
    song_id: item.song_id,
    version_tag: item.version_tag || "",
  });
}

function addToQueue(item: any) {
  player.appendToQueue({
    uid: `search:${item.source}:${item.song_id}`,
    title: item.title,
    artist: item.artist,
    album: item.album,
    cover_url: item.cover_url,
    duration_ms: item.duration_ms,
    source: item.source,
    song_id: item.song_id,
    version_tag: item.version_tag || "",
  });
  app.notify(`已加入播放队列：《${item.title}》`, "info");
}

async function downloadSong(item: any, quality?: string) {
  try {
    await downloads.enqueueTrack({
      source: item.source,
      song_id: item.song_id,
      title: item.title,
      artist: item.artist,
      album: item.album,
      album_id: item.album_id || "",
      cover_url: item.cover_url || "",
      duration_ms: item.duration_ms || 0,
      version_tag: item.version_tag || "",
      ...(quality ? { quality } : {}),
    });
    app.notify(`已加入下载队列：《${item.title}》`, "success");
  } catch (e: any) {
    app.notify(e?.message || "入队失败", "error");
  }
}

async function openArtist(ar: any) {
  drawerOpen.value = true;
  drawerTitle.value = ar.name;
  drawerSubtitle.value = "歌手曲目";
  drawerTracks.value = [];
  drawerArtistCtx.value = { source: ar.source, artist_id: ar.artist_id };
  drawerPage.value = 1;
  drawerHasMore.value = false;
  try {
    const res = await api.get(`/api/artist/${ar.source}/${ar.artist_id}?page=1&page_size=50`);
    drawerTracks.value = res.songs || [];
    drawerHasMore.value = Boolean(res.has_more);
  } catch (e: any) {
    app.notify(e?.message || "加载歌手曲目失败", "error");
  }
}

async function loadMoreArtistSongs() {
  if (!drawerArtistCtx.value || drawerLoadingMore.value) return;
  drawerLoadingMore.value = true;
  const nextPage = drawerPage.value + 1;
  try {
    const { source, artist_id } = drawerArtistCtx.value;
    const res = await api.get(`/api/artist/${source}/${artist_id}?page=${nextPage}&page_size=50`);
    const more = res.songs || [];
    const seen = new Set(drawerTracks.value.map((t) => `${t.source}:${t.song_id}`));
    for (const t of more) {
      const k = `${t.source}:${t.song_id}`;
      if (!seen.has(k)) {
        seen.add(k);
        drawerTracks.value.push(t);
      }
    }
    drawerPage.value = nextPage;
    drawerHasMore.value = Boolean(res.has_more) && more.length > 0;
  } catch (e: any) {
    app.notify(e?.message || "加载更多曲目失败", "error");
  } finally {
    drawerLoadingMore.value = false;
  }
}

async function openAlbum(al: any) {
  drawerOpen.value = true;
  drawerTitle.value = al.name;
  drawerSubtitle.value = `${al.artist} · 专辑曲目`;
  drawerTracks.value = [];
  drawerArtistCtx.value = null;
  drawerHasMore.value = false;
  try {
    const res = await api.get(`/api/album/${al.source}/${al.album_id}`);
    drawerTracks.value = res.tracks || [];
  } catch (e: any) {
    app.notify(e?.message || "加载专辑详情失败", "error");
  }
}

async function downloadAllDrawer() {
  const res = await api.post("/api/downloads/batch", {
    tracks: drawerTracks.value.map((t) => ({
      source: t.source,
      song_id: t.song_id,
      title: t.title,
      artist: t.artist,
      album: t.album,
      cover_url: t.cover_url || "",
      duration_ms: t.duration_ms || 0,
      version_tag: t.version_tag || "",
    })),
  });
  app.notify(`已提交 ${res.created} 首下载任务`, "success");
  drawerOpen.value = false;
}

watch(
  () => route.query.q,
  (val) => {
    const q = String(val || "").trim();
    if (q && q !== search.keyword) {
      search.keyword = q;
      search.runSearch(1);
    }
  }
);

onMounted(() => {
  const q = String(route.query.q || "").trim();
  if (q && (q !== search.keyword || !search.results.length)) {
    search.keyword = q;
    search.runSearch(1);
  }
});
</script>
