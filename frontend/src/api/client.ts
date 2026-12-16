export interface TrackItem {
  source: string;
  song_id: string;
  title: string;
  artist: string;
  artists?: string[];
  album: string;
  album_id?: string;
  cover_url?: string;
  duration_ms: number;
  qualities?: string[];
  version_tag?: string;
  is_trial_only?: boolean;
  trial_duration_ms?: number;
  in_library?: boolean;
  library_track_id?: number | null;
}

export interface DownloadTask {
  id: number;
  source: string;
  resolved_source: string;
  song_id: string;
  title: string;
  artist: string;
  album: string;
  version_tag: string;
  cover_url: string;
  duration_ms: number;
  quality: string;
  actual_format: string;
  actual_bitrate: string;
  status: string;
  stage: string;
  progress: number;
  speed_bps: number;
  file_path: string;
  file_size: number;
  message: string;
  candidates: any[];
  created_at?: string;
}

export interface SourceSummary {
  name: string;
  display_name: string;
  enabled: boolean;
  status: "healthy" | "degraded" | "offline" | "pending" | "disabled";
  is_primary: boolean;
  requires_login_for_download: boolean;
  has_cookie: boolean;
  auto_refresh: boolean;
  api_base_url: string;
  latency_ms: number;
  last_checked_at: string | null;
  affected_tasks: number;
  affected_monitors: number;
  capabilities: Array<{
    capability: string;
    ok: boolean;
    status: string;
    latency_ms: number;
    reason: string;
  }>;
}

class ApiClient {
  private token: string = localStorage.getItem("easy_music_token") || "";

  setToken(token: string) {
    this.token = token;
    if (token) localStorage.setItem("easy_music_token", token);
    else localStorage.removeItem("easy_music_token");
  }

  getToken() {
    return this.token;
  }

  private headers(extra?: Record<string, string>): Record<string, string> {
    const h: Record<string, string> = { "Content-Type": "application/json", ...(extra || {}) };
    if (this.token) h["Authorization"] = `Bearer ${this.token}`;
    return h;
  }

  async request<T = any>(path: string, init?: RequestInit): Promise<T> {
    const isForm = init?.body instanceof FormData;
    const headers = isForm
      ? this.token
        ? { Authorization: `Bearer ${this.token}` }
        : {}
      : this.headers(init?.headers as Record<string, string>);
    const res = await fetch(path, { ...init, headers, credentials: "include" });
    if (!res.ok) {
      let payload: any = null;
      try {
        payload = await res.json();
      } catch {
        // ignore
      }
      const detail = payload?.detail;
      const message =
        typeof detail === "string"
          ? detail
          : detail && typeof detail === "object" && detail.message
          ? String(detail.message)
          : `请求失败 (${res.status})`;
      const err = new Error(message) as Error & { status?: number; detail?: any };
      err.status = res.status;
      err.detail = detail;
      throw err;
    }
    return res.json();
  }

  get<T = any>(path: string) {
    return this.request<T>(path, { method: "GET" });
  }

  post<T = any>(path: string, body?: unknown) {
    const isForm = body instanceof FormData;
    return this.request<T>(path, {
      method: "POST",
      body: isForm ? (body as FormData) : body !== undefined ? JSON.stringify(body) : undefined,
    });
  }

  put<T = any>(path: string, body?: unknown) {
    return this.request<T>(path, {
      method: "PUT",
      body: body !== undefined ? JSON.stringify(body) : undefined,
    });
  }

  del<T = any>(path: string) {
    return this.request<T>(path, { method: "DELETE" });
  }

  withTokenQuery(path: string): string {
    if (!this.token) return path;
    const sep = path.includes("?") ? "&" : "?";
    return `${path}${sep}token=${encodeURIComponent(this.token)}`;
  }
}

export const api = new ApiClient();

export function formatDuration(ms: number): string {
  if (!ms || ms <= 0) return "--:--";
  const totalSec = Math.floor(ms / 1000);
  const m = Math.floor(totalSec / 60);
  const s = totalSec % 60;
  return `${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
}

export function formatBytes(bytes: number): string {
  if (!bytes || bytes <= 0) return "0 B";
  const units = ["B", "KB", "MB", "GB"];
  let v = bytes;
  let i = 0;
  while (v >= 1024 && i < units.length - 1) {
    v /= 1024;
    i++;
  }
  return `${v.toFixed(i === 0 ? 0 : 1)} ${units[i]}`;
}
