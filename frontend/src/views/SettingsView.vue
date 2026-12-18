<template>
  <div class="space-y-8">
    <!-- Section 1: Music Source Provider Cards (2x2 Grid, §5.3) -->
    <section class="space-y-4">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h1 class="text-xl font-bold text-gradient">音源状态管理</h1>
          <p class="text-xs mt-0.5" style="color: var(--text-secondary)">
            隔离各平台故障 · 酷我默认开箱即用 · 网易云由容器内置 API 托管
          </p>
        </div>
        <button @click="testAllEnabled" class="btn-ghost px-3.5 py-2 text-xs inline-flex items-center gap-1.5" :disabled="testingAll">
          <Activity class="w-3.5 h-3.5" />
          <span>{{ testingAll ? "检测中..." : "检测全部已启用音源" }}</span>
        </button>
      </div>

      <!-- Contextual Affected-Tasks Alert (replaces duplicated download queue, §5.3) -->
      <div
        v-for="s in affectedSources"
        :key="`alert-${s.name}`"
        class="panel px-4 py-3 flex flex-wrap items-center justify-between gap-3 text-sm"
        style="border-color: var(--amber)"
      >
        <span style="color: var(--amber)">
          {{ s.display_name }} 当前受限或异常，影响 {{ s.affected_tasks }} 个下载任务
        </span>
        <RouterLink
          :to="{ path: '/downloads', query: { source: s.name, status: 'attention' } }"
          class="text-xs font-semibold underline"
          style="color: var(--accent)"
        >
          查看受影响任务 →
        </RouterLink>
      </div>

      <div class="grid grid-cols-1 md:grid-cols-2 gap-4">
        <div
          v-for="s in app.sources"
          :key="s.name"
          class="panel source-card p-5 space-y-4"
          :class="{ 'opacity-65': !s.enabled }"
        >
          <!-- Card Header: Name + Status + Toggle -->
          <div class="flex items-start justify-between gap-3">
            <div class="space-y-1">
              <div class="flex items-center gap-2">
                <span class="font-bold text-base">{{ s.display_name }}</span>
                <span class="text-xs uppercase" style="color: var(--text-muted)">({{ s.name }})</span>
                <span
                  v-if="s.is_primary"
                  class="px-1.5 py-0.5 rounded text-[10px] font-medium"
                  style="background: var(--accent-soft); color: var(--accent)"
                >
                  默认首选
                </span>
                <span
                  v-if="s.has_cookie"
                  class="px-1.5 py-0.5 rounded text-[10px] font-medium"
                  style="background: var(--accent-soft); color: var(--accent)"
                >
                  已登录 ✓
                </span>
              </div>
              <div class="flex items-center gap-2 text-xs">
                <span
                  class="w-2 h-2 rounded-full"
                  :class="{ 'status-dot--pulse': s.enabled && s.status === 'healthy' }"
                  :style="{ background: dotColor(s.status) }"
                />
                <span :style="{ color: dotColor(s.status) }">{{ statusLabel(s.status) }}</span>
                <span v-if="s.latency_ms" style="color: var(--text-muted)">· {{ s.latency_ms }}ms</span>
              </div>
            </div>

            <button
              @click="toggleSource(s)"
              class="w-11 h-6 rounded-full transition-colors relative shrink-0"
              :style="{ background: s.enabled ? 'var(--accent)' : 'var(--bg-elevated)' }"
              :aria-label="`切换 ${s.display_name}`"
            >
              <span
                class="w-4 h-4 rounded-full bg-white absolute top-1 transition-transform"
                :style="{ left: s.enabled ? '24px' : '4px' }"
              />
            </button>
          </div>

          <!-- Per-Capability Pills -->
          <div class="flex flex-wrap gap-1.5">
            <span
              v-for="c in s.capabilities"
              :key="c.capability"
              class="px-2 py-0.5 rounded-md text-[11px]"
              :style="
                c.ok
                  ? { background: 'var(--bg-app)', color: 'var(--text-primary)' }
                  : { background: 'var(--amber-soft)', color: 'var(--amber)' }
              "
              :title="c.reason"
            >
              {{ capLabel(c.capability) }} {{ c.ok ? "✓" : "!" }}
            </span>
            <span v-if="!s.capabilities.length" class="text-xs" style="color: var(--text-muted)">
              尚未检测，点击「详情」或「检测」验证实时能力
            </span>
          </div>

          <!-- Primary Action + Expand Details -->
          <div class="flex items-center justify-between gap-2 pt-1">
            <div class="flex flex-wrap items-center gap-2">
              <button
                v-if="s.name === 'netease' && s.enabled"
                @click="openQrModal('netease', 'default')"
                class="btn-primary px-3 py-1.5 text-xs"
              >
                {{ s.has_cookie ? "重新扫码登录" : "扫码登录网易云" }}
              </button>
              <button
                v-if="s.name === 'qqvip' && s.enabled"
                @click="openQrModal('qqvip', 'qq')"
                class="btn-primary px-3 py-1.5 text-xs"
              >
                {{ s.has_cookie ? "重新扫码登录" : "QQ / 微信扫码登录" }}
              </button>
              <button
                v-if="s.name === 'kg' && s.enabled"
                @click="openQrModal('kg', 'default')"
                class="btn-primary px-3 py-1.5 text-xs"
              >
                {{ s.has_cookie ? "重新扫码登录" : "扫码登录酷狗" }}
              </button>
              <button
                @click="testSingleSource(s.name)"
                class="btn-ghost px-3 py-1.5 text-xs"
                :disabled="testingSource === s.name"
              >
                {{ testingSource === s.name ? "检测中..." : "测试连通性" }}
              </button>
            </div>
            <button @click="toggleDetails(s.name)" class="text-xs font-medium shrink-0" style="color: var(--text-secondary)">
              {{ expanded[s.name] ? "收起详情" : "详情与配置" }}
            </button>
          </div>

          <!-- Expandable Details (API URL, Cookie, Capability Reasons) -->
          <div v-if="expanded[s.name]" class="pt-3 border-t space-y-3" style="border-color: var(--border-subtle)">
            <div v-if="s.name === 'netease' || s.name === 'kg'" class="space-y-1">
              <label class="text-xs" style="color: var(--text-secondary)">
                API 节点地址
                {{ s.name === "netease" ? "(默认容器内置 http://127.0.0.1:3000)" : "(默认容器内置 http://127.0.0.1:3001)" }}
              </label>
              <div class="flex gap-2">
                <input
                  v-model="draftUrls[s.name]"
                  placeholder="http://127.0.0.1:3000"
                  class="flex-1 px-3 py-1.5 rounded-lg text-xs outline-none"
                  style="background: var(--bg-app); border: 1px solid var(--border-subtle); color: var(--text-primary)"
                />
                <button @click="saveSourceUrl(s.name)" class="btn-ghost px-3 py-1.5 text-xs">保存</button>
              </div>
            </div>

            <div v-if="s.name === 'qqvip' || s.name === 'netease' || s.name === 'kg'" class="space-y-1">
              <div class="flex items-center justify-between">
                <label class="text-xs" style="color: var(--text-secondary)">
                  登录 Cookie {{ s.has_cookie ? "(已持久化保存到 SQLite)" : "(未登录)" }}
                </label>
                <button
                  v-if="s.has_cookie"
                  @click="clearSourceCookie(s.name)"
                  class="text-[11px]"
                  style="color: var(--danger)"
                >
                  退出登录
                </button>
              </div>
              <div class="flex gap-2">
                <input
                  v-model="draftCookies[s.name]"
                  type="password"
                  placeholder="扫码登录会自动保存，此处仅作手动覆盖"
                  class="flex-1 px-3 py-1.5 rounded-lg text-xs outline-none"
                  style="background: var(--bg-app); border: 1px solid var(--border-subtle); color: var(--text-primary)"
                />
                <button @click="saveSourceCookie(s.name)" class="btn-ghost px-3 py-1.5 text-xs">保存</button>
              </div>
            </div>

            <div v-if="s.capabilities.length" class="space-y-1 text-[11px]" style="color: var(--text-muted)">
              <div v-for="c in s.capabilities" :key="c.capability">
                {{ capLabel(c.capability) }}：{{ c.reason }}
              </div>
            </div>
          </div>
        </div>
      </div>
    </section>

    <!-- Section 2: Download, Appearance & Security Settings -->
    <section class="grid grid-cols-1 md:grid-cols-2 gap-5">
      <div class="panel p-5 space-y-4">
        <h2 class="text-base font-bold">下载与文件规则</h2>
        <div class="space-y-3 text-sm">
          <div class="flex items-center justify-between gap-4">
            <span style="color: var(--text-secondary)">默认音质策略</span>
            <select
              v-model="form.default_quality"
              class="px-3 py-1.5 rounded-lg text-xs"
              style="background: var(--bg-app); border: 1px solid var(--border-subtle); color: var(--text-primary)"
            >
              <option value="auto">最高可用（优先 FLAC）</option>
              <option value="flac">指定 FLAC 无损</option>
              <option value="320k">HQ 320K MP3</option>
              <option value="128k">标准 128K MP3</option>
            </select>
          </div>
          <div class="flex items-center justify-between gap-4">
            <span style="color: var(--text-secondary)">同时下载任务数</span>
            <input
              v-model.number="form.concurrency"
              type="number"
              min="1"
              max="8"
              class="w-20 px-3 py-1.5 rounded-lg text-xs text-center"
              style="background: var(--bg-app); border: 1px solid var(--border-subtle); color: var(--text-primary)"
            />
          </div>
          <div class="space-y-1">
            <span class="text-xs" style="color: var(--text-secondary)">路径与命名模板（兼容 Emby / Jellyfin）</span>
            <input
              v-model="form.file_template"
              class="w-full px-3 py-1.5 rounded-lg text-xs"
              style="background: var(--bg-app); border: 1px solid var(--border-subtle); color: var(--text-primary)"
            />
          </div>
          <label class="flex items-center justify-between cursor-pointer">
            <span style="color: var(--text-secondary)">同时下载同名 .lrc 歌词</span>
            <input v-model="form.download_lyric" type="checkbox" class="w-4 h-4" />
          </label>
          <label class="flex items-center justify-between cursor-pointer">
            <span style="color: var(--text-secondary)">保存专辑目录 cover.jpg</span>
            <input v-model="form.save_cover_file" type="checkbox" class="w-4 h-4" />
          </label>
          <label class="flex items-center justify-between cursor-pointer">
            <span style="color: var(--text-secondary)">允许跨源自动兜底匹配</span>
            <input v-model="form.allow_fallback" type="checkbox" class="w-4 h-4" />
          </label>
        </div>
        <button @click="saveSettings" class="btn-primary px-4 py-2 text-xs">保存下载偏好</button>
      </div>

      <div class="panel p-5 space-y-4">
        <h2 class="text-base font-bold">外观与访问安全</h2>
        <div class="space-y-4 text-sm">
          <div class="space-y-3">
            <div class="flex items-center justify-between gap-2">
              <span style="color: var(--text-secondary)">界面主题</span>
              <span class="text-xs" style="color: var(--text-muted)">
                当前：{{ app.theme === "light" ? "白天模式" : "黑夜模式" }}
              </span>
            </div>
            <div class="grid grid-cols-2 sm:grid-cols-4 gap-1.5">
              <button
                type="button"
                @click="app.setThemeMode('schedule')"
                class="px-2.5 py-2 rounded-xl text-xs font-medium inline-flex items-center justify-center gap-1.5 transition-colors"
                :style="
                  app.themeMode === 'schedule'
                    ? { background: 'var(--accent-soft)', color: 'var(--accent)', border: '1px solid color-mix(in srgb, var(--accent) 35%, transparent)' }
                    : { background: 'var(--bg-app)', color: 'var(--text-secondary)', border: '1px solid var(--border-subtle)' }
                "
              >
                <Clock class="w-3.5 h-3.5" />
                <span>按时间自动</span>
              </button>
              <button
                type="button"
                @click="app.setThemeMode('light')"
                class="px-2.5 py-2 rounded-xl text-xs font-medium inline-flex items-center justify-center gap-1.5 transition-colors"
                :style="
                  app.themeMode === 'light'
                    ? { background: 'var(--accent-soft)', color: 'var(--accent)', border: '1px solid color-mix(in srgb, var(--accent) 35%, transparent)' }
                    : { background: 'var(--bg-app)', color: 'var(--text-secondary)', border: '1px solid var(--border-subtle)' }
                "
              >
                <Sun class="w-3.5 h-3.5" />
                <span>白天</span>
              </button>
              <button
                type="button"
                @click="app.setThemeMode('dark')"
                class="px-2.5 py-2 rounded-xl text-xs font-medium inline-flex items-center justify-center gap-1.5 transition-colors"
                :style="
                  app.themeMode === 'dark'
                    ? { background: 'var(--accent-soft)', color: 'var(--accent)', border: '1px solid color-mix(in srgb, var(--accent) 35%, transparent)' }
                    : { background: 'var(--bg-app)', color: 'var(--text-secondary)', border: '1px solid var(--border-subtle)' }
                "
              >
                <Moon class="w-3.5 h-3.5" />
                <span>黑夜</span>
              </button>
              <button
                type="button"
                @click="app.setThemeMode('system')"
                class="px-2.5 py-2 rounded-xl text-xs font-medium inline-flex items-center justify-center gap-1.5 transition-colors"
                :style="
                  app.themeMode === 'system'
                    ? { background: 'var(--accent-soft)', color: 'var(--accent)', border: '1px solid color-mix(in srgb, var(--accent) 35%, transparent)' }
                    : { background: 'var(--bg-app)', color: 'var(--text-secondary)', border: '1px solid var(--border-subtle)' }
                "
              >
                <Monitor class="w-3.5 h-3.5" />
                <span>跟随系统</span>
              </button>
            </div>

            <div
              v-if="app.themeMode === 'schedule'"
              class="p-3 rounded-xl space-y-2.5"
              style="background: var(--bg-app); border: 1px solid var(--border-subtle)"
            >
              <div class="grid grid-cols-2 gap-3">
                <label class="space-y-1 block">
                  <span class="block text-xs" style="color: var(--text-secondary)">白天开始时间</span>
                  <input
                    type="time"
                    :value="app.themeSchedule.dayStart"
                    @change="onScheduleTimeChange('dayStart', $event)"
                    class="em-input w-full px-2.5 py-1.5 rounded-lg text-xs outline-none tabular-nums"
                    style="background: var(--bg-panel); border: 1px solid var(--border-subtle); color: var(--text-primary)"
                  />
                </label>
                <label class="space-y-1 block">
                  <span class="block text-xs" style="color: var(--text-secondary)">黑夜开始时间</span>
                  <input
                    type="time"
                    :value="app.themeSchedule.nightStart"
                    @change="onScheduleTimeChange('nightStart', $event)"
                    class="em-input w-full px-2.5 py-1.5 rounded-lg text-xs outline-none tabular-nums"
                    style="background: var(--bg-panel); border: 1px solid var(--border-subtle); color: var(--text-primary)"
                  />
                </label>
              </div>
              <div class="flex flex-wrap items-center justify-between gap-2 text-[11px]" style="color: var(--text-muted)">
                <span>{{ app.nextScheduleSwitchText }}</span>
                <button
                  type="button"
                  @click="app.resetThemeSchedule()"
                  class="underline hover:opacity-80"
                  style="color: var(--accent)"
                >
                  恢复默认 (07:00 / 19:00)
                </button>
              </div>
            </div>

            <p v-else-if="app.themeMode === 'system'" class="text-xs" style="color: var(--text-muted)">
              自动同步设备外观（当前系统偏好：{{ app.systemPrefersDark ? "深色" : "浅色" }}）
            </p>
          </div>

          <div class="pt-3 border-t space-y-2.5" style="border-color: var(--border-subtle)">
            <div class="flex items-center justify-between gap-2">
              <div>
                <div class="font-medium">海外音源独立代理</div>
                <div class="text-xs" style="color: var(--text-muted)">
                  仅对 YouTube Music / Spotify / LRCLIB 生效，不影响国内直连
                </div>
              </div>
              <select
                v-model="form.overseas_proxy_mode"
                class="px-2.5 py-1.5 rounded-lg text-xs"
                style="background: var(--bg-app); border: 1px solid var(--border-subtle); color: var(--text-primary)"
              >
                <option value="inherit">继承环境变量</option>
                <option value="direct">强制直连</option>
                <option value="custom">自定义代理</option>
              </select>
            </div>
            <div class="flex gap-2">
              <input
                v-model="form.overseas_proxy"
                :disabled="form.overseas_proxy_mode !== 'custom'"
                placeholder="例如 http://192.168.31.119:7890 或 socks5://..."
                class="flex-1 px-3 py-2 rounded-lg text-xs outline-none disabled:opacity-50"
                style="background: var(--bg-app); border: 1px solid var(--border-subtle); color: var(--text-primary)"
              />
              <button @click="saveOverseasProxy" class="btn-ghost px-3.5 py-2 text-xs shrink-0">保存</button>
            </div>
          </div>

          <div class="pt-3 border-t space-y-3" style="border-color: var(--border-subtle)">
            <label class="flex items-center justify-between cursor-pointer">
              <div>
                <div>启用访问密码保护</div>
                <div class="text-xs" style="color: var(--text-muted)">局域网默认关闭，公网反代建议开启</div>
              </div>
              <input v-model="form.auth_enabled" type="checkbox" class="w-4 h-4" />
            </label>
            <input
              v-model="newPassword"
              type="password"
              placeholder="设置或修改访问密码（开启保护时必填）"
              class="w-full px-3 py-2 rounded-lg text-xs outline-none"
              style="background: var(--bg-app); border: 1px solid var(--border-subtle); color: var(--text-primary)"
            />
            <button @click="saveSecurity" class="btn-ghost px-4 py-2 text-xs">保存安全设置</button>
          </div>

          <div class="pt-3 border-t text-xs flex items-center justify-between" style="border-color: var(--border-subtle); color: var(--text-muted)">
            <span>Easy Music v{{ app.version }}</span>
            <span>All-in-One Docker</span>
          </div>
        </div>
      </div>
    </section>

    <!-- Section 3: OpenSubsonic / Subsonic Native App Access -->
    <section class="panel p-5 space-y-4">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div>
          <div class="flex items-center gap-2">
            <h2 class="text-base font-bold">Subsonic / OpenSubsonic 原生客户端接入</h2>
            <span
              class="px-2 py-0.5 rounded-full text-[11px] font-medium"
              :style="
                form.subsonic_enabled
                  ? { background: 'var(--accent-soft)', color: 'var(--accent)' }
                  : { background: 'var(--bg-app)', color: 'var(--text-muted)' }
              "
            >
              {{ form.subsonic_enabled ? "已开启" : "已关闭" }}
            </span>
          </div>
          <p class="text-xs mt-0.5" style="color: var(--text-secondary)">
            支持 Symfonium、音流、Tempo 等原生音乐 App 直连 · 自带「今日每日推荐」动态歌单（自动跨源完整直出，点红心自动触发 NAS 下载）与同步滚动歌词
          </p>
        </div>
        <label class="inline-flex items-center gap-2 text-xs cursor-pointer select-none">
          <span style="color: var(--text-secondary)">启用接口</span>
          <input v-model="form.subsonic_enabled" type="checkbox" class="w-4 h-4" />
        </label>
      </div>

      <div class="grid grid-cols-1 md:grid-cols-3 gap-3 text-sm">
        <div class="space-y-1">
          <span class="block text-xs" style="color: var(--text-secondary)">服务器地址（填入客户端）</span>
          <div class="flex gap-1.5">
            <input
              :value="subsonicServerUrl"
              readonly
              class="flex-1 min-w-0 px-3 py-2 rounded-lg text-xs outline-none select-all"
              style="background: var(--bg-app); border: 1px solid var(--border-subtle); color: var(--text-primary)"
            />
            <button type="button" @click="copySubsonicUrl" class="btn-ghost px-3 py-2 text-xs shrink-0 inline-flex items-center gap-1">
              <Copy class="w-3.5 h-3.5" />
              <span>复制</span>
            </button>
          </div>
        </div>

        <div class="space-y-1">
          <span class="block text-xs" style="color: var(--text-secondary)">用户名</span>
          <input
            v-model="form.subsonic_username"
            placeholder="easymusic"
            class="em-input w-full px-3 py-2 rounded-lg text-xs outline-none"
            style="background: var(--bg-app); border: 1px solid var(--border-subtle); color: var(--text-primary)"
          />
        </div>

        <div class="space-y-1">
          <span class="block text-xs" style="color: var(--text-secondary)">连接密码（建议公网修改为强密码）</span>
          <div class="flex gap-1.5">
            <input
              v-model="form.subsonic_password"
              :type="showSubsonicPassword ? 'text' : 'password'"
              placeholder="easymusic"
              class="em-input flex-1 min-w-0 px-3 py-2 rounded-lg text-xs outline-none"
              style="background: var(--bg-app); border: 1px solid var(--border-subtle); color: var(--text-primary)"
            />
            <button
              type="button"
              @click="showSubsonicPassword = !showSubsonicPassword"
              class="btn-ghost px-2.5 py-2 text-xs shrink-0"
              :aria-label="showSubsonicPassword ? '隐藏密码' : '显示密码'"
            >
              <EyeOff v-if="showSubsonicPassword" class="w-3.5 h-3.5" />
              <Eye v-else class="w-3.5 h-3.5" />
            </button>
          </div>
        </div>
      </div>

      <div class="flex flex-wrap items-center justify-between gap-2 pt-1">
        <span class="text-[11px]" style="color: var(--text-muted)">
          兼容 Subsonic 1.16.1 / OpenSubsonic（支持 MD5 Token 与明文鉴权、HTTP Range 拖动、JSON/XML）
        </span>
        <button type="button" @click="saveSubsonic" class="btn-primary px-4 py-2 text-xs">保存 Subsonic 设置</button>
      </div>
    </section>

    <!-- Unified QR Login Modal (Mobile-safe z-[60] bottom sheet) -->
    <div
      v-if="qrModal.open"
      class="fixed inset-0 z-[60] flex items-end sm:items-center justify-center bg-black/75 p-0 sm:p-4"
      @click.self="closeQrModal"
    >
      <div
        class="panel w-full sm:max-w-xs p-6 text-center space-y-4 rounded-b-none sm:rounded-2xl max-h-[88dvh] overflow-y-auto"
        style="padding-bottom: calc(1.5rem + env(safe-area-inset-bottom))"
      >
        <h3 class="text-base font-bold">{{ qrTitle }}</h3>
        <!-- QQ / WeChat Mode Switcher for QQ Music & KuGou Music -->
        <div
          v-if="qrModal.source === 'qqvip' || qrModal.source === 'kg'"
          class="grid grid-cols-2 gap-1.5 p-1 rounded-xl text-xs"
          style="background: var(--bg-app); border: 1px solid var(--border-subtle)"
        >
          <button
            @click="openQrModal(qrModal.source, qrModal.source === 'qqvip' ? 'qq' : 'default')"
            class="py-1.5 rounded-lg font-medium"
            :style="qrModal.mode !== 'wechat' ? { background: 'var(--accent-soft)', color: 'var(--accent)' } : { color: 'var(--text-secondary)' }"
          >
            {{ qrModal.source === "qqvip" ? "QQ 扫码" : "酷狗 App 扫码" }}
          </button>
          <button
            @click="openQrModal(qrModal.source, 'wechat')"
            class="py-1.5 rounded-lg font-medium"
            :style="qrModal.mode === 'wechat' ? { background: 'var(--accent-soft)', color: 'var(--accent)' } : { color: 'var(--text-secondary)' }"
          >
            微信扫码
          </button>
        </div>
        <div class="w-48 h-48 mx-auto rounded-xl bg-white p-2 flex items-center justify-center">
          <img v-if="qrModal.image" :src="qrModal.image" class="w-full h-full object-contain" />
          <span v-else class="text-xs text-slate-500">正在生成二维码...</span>
        </div>
        <p class="text-xs" style="color: var(--text-secondary)">{{ qrModal.statusText }}</p>
        <div class="flex gap-2">
          <button @click="openQrModal(qrModal.source, qrModal.mode)" class="btn-ghost flex-1 py-2 text-xs">刷新二维码</button>
          <button @click="closeQrModal" class="btn-ghost flex-1 py-2 text-xs">关闭</button>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, onUnmounted, reactive, ref } from "vue";
import { RouterLink } from "vue-router";
import { Activity, Clock, Copy, Eye, EyeOff, Monitor, Moon, Sun } from "lucide-vue-next";
import { api, type SourceSummary } from "../api/client";
import { useAppStore } from "../stores/app";

const app = useAppStore();

function onScheduleTimeChange(field: "dayStart" | "nightStart", ev: Event) {
  const value = (ev.target as HTMLInputElement).value;
  if (!value) return;
  if (field === "dayStart") {
    app.setThemeSchedule(value, app.themeSchedule.nightStart);
  } else {
    app.setThemeSchedule(app.themeSchedule.dayStart, value);
  }
}

const testingAll = ref(false);
const testingSource = ref("");
const expanded = reactive<Record<string, boolean>>({});
const draftUrls = reactive<Record<string, string>>({});
const draftCookies = reactive<Record<string, string>>({});

const form = reactive({
  default_quality: "auto",
  concurrency: 3,
  file_template: "${artist}/${album}/${title}",
  download_lyric: true,
  save_cover_file: false,
  allow_fallback: true,
  overseas_proxy_mode: "inherit",
  overseas_proxy: "",
  auth_enabled: false,
  subsonic_enabled: true,
  subsonic_username: "easymusic",
  subsonic_password: "easymusic",
});
const newPassword = ref("");
const showSubsonicPassword = ref(false);
const subsonicServerUrl = computed(() => (typeof window !== "undefined" ? window.location.origin : ""));

const qrModal = reactive({ open: false, source: "", mode: "default", key: "", image: "", statusText: "" });
let qrTimer: number | undefined;

const qrTitle = computed(() => {
  if (qrModal.source === "qqvip") return "QQ 音乐扫码登录";
  if (qrModal.source === "kg") return "酷狗音乐扫码登录";
  return "网易云扫码登录";
});

const affectedSources = computed(() =>
  app.sources.filter((s) => s.enabled && s.affected_tasks > 0 && (s.status === "degraded" || s.status === "offline"))
);

function dotColor(st: string) {
  if (st === "healthy") return "var(--accent)";
  if (st === "degraded") return "var(--amber)";
  if (st === "offline") return "var(--danger)";
  return "var(--text-muted)";
}

function statusLabel(st: string) {
  return (
    ({
      healthy: "运行正常",
      degraded: "部分受限",
      offline: "连接异常",
      pending: "待检测",
      disabled: "未启用",
    } as Record<string, string>)[st] || st
  );
}

function capLabel(c: string) {
  return ({ search: "搜索", playlist: "歌单解析", stream: "试听", download: "下载", lyric: "歌词" } as Record<string, string>)[c] || c;
}

function toggleDetails(name: string) {
  expanded[name] = !expanded[name];
}

async function toggleSource(s: SourceSummary) {
  if (s.enabled && s.affected_monitors > 0) {
    if (!window.confirm(`关闭 ${s.display_name} 将影响 ${s.affected_monitors} 个歌单订阅，确认关闭吗？`)) return;
  }
  const res = await api.put(`/api/sources/${s.name}`, { enabled: !s.enabled });
  app.sources = res.sources;
}

async function testSingleSource(name: string) {
  testingSource.value = name;
  try {
    const res = await api.post(`/api/sources/${name}/health`);
    app.sources = res.sources;
  } catch (e: any) {
    app.notify(e?.message || "检测失败", "error");
  } finally {
    testingSource.value = "";
  }
}

async function testAllEnabled() {
  testingAll.value = true;
  try {
    for (const s of app.sources.filter((x) => x.enabled)) {
      const res = await api.post(`/api/sources/${s.name}/health`);
      app.sources = res.sources;
    }
    app.notify("已完成全部已启用音源检测", "success");
  } finally {
    testingAll.value = false;
  }
}

async function saveSourceUrl(name: string) {
  const res = await api.put(`/api/sources/${name}`, { api_base_url: draftUrls[name] || "" });
  app.sources = res.sources;
  app.notify("已保存 API 地址", "success");
}

async function saveSourceCookie(name: string) {
  const val = (draftCookies[name] || "").trim();
  if (!val) {
    app.notify("请先输入 Cookie 内容（如需清除请点击「退出登录」）", "warning");
    return;
  }
  const res = await api.put(`/api/sources/${name}`, { cookie: val });
  app.sources = res.sources;
  draftCookies[name] = "";
  app.notify("已保存 Cookie 并持久化到数据库", "success");
}

async function clearSourceCookie(name: string) {
  const res = await api.put(`/api/sources/${name}`, { cookie: "" });
  app.sources = res.sources;
  app.notify("已退出登录并清除 Cookie", "info");
}

async function openQrModal(source: string, mode = "default") {
  if (qrTimer) clearInterval(qrTimer);
  qrModal.open = true;
  qrModal.source = source;
  qrModal.mode = mode;
  qrModal.image = "";
  qrModal.statusText = "正在获取二维码...";
  try {
    const res = await api.get(`/api/sources/${source}/qr?mode=${encodeURIComponent(mode)}`);
    if (res.error) {
      qrModal.statusText = res.error;
      return;
    }
    qrModal.key = res.key;
    qrModal.image = res.qr_image;
    qrModal.statusText = res.message || "请使用 App 扫码，成功后自动保存账号";
    qrTimer = window.setInterval(async () => {
      try {
        const chk = await api.get(`/api/sources/${source}/qr/check?key=${encodeURIComponent(qrModal.key)}`);
        qrModal.statusText = chk.message || chk.status;
        if (chk.status === "confirmed") {
          closeQrModal();
          await app.fetchSources();
          app.notify("扫码登录成功，账号信息已自动保存！", "success");
        } else if (chk.status === "expired" || chk.status === "error") {
          clearInterval(qrTimer);
        }
      } catch {
        // ignore
      }
    }, 2000);
  } catch (e: any) {
    qrModal.statusText = e?.message || "获取二维码失败";
  }
}

function closeQrModal() {
  qrModal.open = false;
  if (qrTimer) clearInterval(qrTimer);
}

async function loadSettings() {
  const res = await api.get("/api/settings");
  form.default_quality = res.default_quality;
  form.concurrency = res.concurrency;
  form.file_template = res.file_template;
  form.download_lyric = res.download_lyric;
  form.save_cover_file = res.save_cover_file;
  form.allow_fallback = res.allow_fallback;
  form.overseas_proxy_mode = res.overseas_proxy_mode || "inherit";
  form.overseas_proxy = res.overseas_proxy || "";
  form.auth_enabled = res.auth_enabled;
  form.subsonic_enabled = res.subsonic_enabled !== false;
  form.subsonic_username = res.subsonic_username || "easymusic";
  form.subsonic_password = res.subsonic_password || "easymusic";
}

async function copySubsonicUrl() {
  try {
    await navigator.clipboard.writeText(subsonicServerUrl.value);
    app.notify("已复制 Subsonic 服务器地址", "success");
  } catch {
    app.notify("复制失败，请手动选中地址复制", "warning");
  }
}

async function saveSubsonic() {
  const uname = form.subsonic_username.trim();
  const pw = form.subsonic_password;
  if (!uname || !pw) {
    app.notify("Subsonic 用户名和密码不能为空", "warning");
    return;
  }
  const res = await api.put("/api/settings", {
    subsonic_enabled: form.subsonic_enabled,
    subsonic_username: uname,
    subsonic_password: pw,
  });
  form.subsonic_enabled = res.subsonic_enabled !== false;
  form.subsonic_username = res.subsonic_username || uname;
  form.subsonic_password = res.subsonic_password || pw;
  app.notify("Subsonic 客户端接入配置已保存", "success");
}

async function saveOverseasProxy() {
  const res = await api.put("/api/settings", {
    overseas_proxy_mode: form.overseas_proxy_mode,
    overseas_proxy: form.overseas_proxy_mode === "custom" ? form.overseas_proxy : "",
  });
  form.overseas_proxy_mode = res.overseas_proxy_mode;
  form.overseas_proxy = res.overseas_proxy || "";
  app.notify("海外音源代理模式已保存", "success");
}

async function saveSettings() {
  await api.put("/api/settings", {
    default_quality: form.default_quality,
    concurrency: form.concurrency,
    file_template: form.file_template,
    download_lyric: form.download_lyric,
    save_cover_file: form.save_cover_file,
    allow_fallback: form.allow_fallback,
  });
  app.notify("下载偏好已保存", "success");
}

async function saveSecurity() {
  try {
    await api.put("/api/settings", {
      auth_enabled: form.auth_enabled,
      auth_password: newPassword.value.trim() || undefined,
    });
    newPassword.value = "";
    app.notify("安全设置已保存", "success");
  } catch (e: any) {
    app.notify(e?.message || "保存失败", "error");
  }
}

onMounted(async () => {
  await Promise.all([app.fetchSources(), loadSettings()]);
  for (const s of app.sources) {
    draftUrls[s.name] = s.api_base_url || "";
  }
});

onUnmounted(() => {
  if (qrTimer) clearInterval(qrTimer);
});
</script>
