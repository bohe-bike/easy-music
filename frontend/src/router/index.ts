import { createRouter, createWebHistory } from "vue-router";
import DailyRecommendView from "../views/DailyRecommendView.vue";
import SearchView from "../views/SearchView.vue";
import ImportView from "../views/ImportView.vue";
import DownloadsView from "../views/DownloadsView.vue";
import LibraryView from "../views/LibraryView.vue";
import SettingsView from "../views/SettingsView.vue";

export const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: "/", name: "daily", component: DailyRecommendView },
    { path: "/search", name: "search", component: SearchView },
    { path: "/import", name: "import", component: ImportView },
    { path: "/downloads", name: "downloads", component: DownloadsView },
    { path: "/library", name: "library", component: LibraryView },
    { path: "/settings", name: "settings", component: SettingsView },
  ],
});
