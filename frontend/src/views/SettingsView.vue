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
            placeholder="请设置专用用户名"
            class="em-input w-full px-3 py-2 rounded-lg text-xs outline-none"
            style="background: var(--bg-app); border: 1px solid var(--border-subtle); color: var(--text-primary)"
          />
        </div>

        <div class="space-y-1">
          <span class="block text-xs" style="color: var(--text-secondary)">
            连接密码 {{ form.subsonic_has_password ? "(已配置，留空不修改)" : "(启用前必填)" }}
          </span>
          <div class="flex gap-1.5">
            <input
              v-model="form.subsonic_password"
              :type="showSubsonicPassword ? 'text' : 'password'"
              :placeholder="form.subsonic_has_password ? '已配置（输入新密码可覆盖）' : '请设置专用强密码'"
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
          <p v-if="form.subsonic_using_default_password" class="text-[11px]" style="color: var(--amber)">
            检测到正在使用旧版预设密码，请尽快修改为专用强密码！
          </p>
        </div>
      </div>

      <div class="flex flex-wrap items-center justify-between gap-2 pt-1">
        <span class="text-[11px]" style="color: var(--text-muted)">
          兼容 Subsonic 1.16.1 / OpenSubsonic（支持 MD5 Token 与明文鉴权、HTTP Range 拖动、JSON/XML）
        </span>
        <button type="button" @click="saveSubsonic" class="btn-primary px-4 py-2 text-xs">保存 Subsonic 设置</button>
      </div>
    </section>

    <!-- Section 4: Optional Plex / Plexamp Daily Recommendation Sync -->
    <section class="panel p-5 space-y-4">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div>
          <div class="flex items-center gap-2">
            <h2 class="text-base font-bold">Plex / Plexamp 每日推荐同步</h2>
            <span
              class="px-2 py-0.5 rounded-full text-[11px] font-medium"
              :style="
                plexStatus.running
                  ? { background: 'var(--amber-soft)', color: 'var(--amber)' }
                  : plexForm.enabled
                  ? { background: 'var(--accent-soft)', color: 'var(--accent)' }
                  : { background: 'var(--bg-app)', color: 'var(--text-muted)' }
              "
            >
              {{ plexStatus.running ? "同步中..." : plexForm.enabled ? "已开启" : "未开启（可选）" }}
            </span>
          </div>
          <p class="text-xs mt-0.5" style="color: var(--text-secondary)">
            将每日推荐落地到独立子目录（不污染 Easy Music 主曲库），自动通知 Plex 扫描并更新「{{ plexForm.playlist_name || "今日每日推荐" }}」歌单；在 Plexamp 点赞/高评分的歌曲次日自动移入永久主曲库
          </p>
        </div>
        <label class="inline-flex items-center gap-2 text-xs cursor-pointer select-none">
          <span style="color: var(--text-secondary)">启用 Plex 同步</span>
          <input v-model="plexForm.enabled" type="checkbox" class="w-4 h-4" />
        </label>
      </div>

      <div class="grid grid-cols-1 md:grid-cols-2 gap-3 text-sm">
        <div class="space-y-1">
          <span class="block text-xs" style="color: var(--text-secondary)">Plex 服务器地址（容器内请填 NAS 局域网 IP）</span>
          <input
            v-model="plexForm.url"
            placeholder="例如 http://192.168.1.100:32400"
            class="em-input w-full px-3 py-2 rounded-lg text-xs outline-none"
            style="background: var(--bg-app); border: 1px solid var(--border-subtle); color: var(--text-primary)"
          />
        </div>

        <div class="space-y-1">
          <div class="flex items-center justify-between">
            <span class="block text-xs" style="color: var(--text-secondary)">
              X-Plex-Token {{ plexForm.has_token ? "(已保存，留空不修改)" : "(必填)" }}
            </span>
            <button
              type="button"
              @click="testPlex"
              :disabled="testingPlex"
              class="text-[11px] font-medium underline"
              style="color: var(--accent)"
            >
              {{ testingPlex ? "检测中..." : "测试连接 & 拉取音乐库" }}
            </button>
          </div>
          <input
            v-model="plexForm.token"
            type="password"
            :placeholder="plexForm.has_token ? plexForm.token_masked || '已配置（输入新值可覆盖）' : '在 Plex 网页端任意曲目 XML 链接里获取 X-Plex-Token'"
            class="em-input w-full px-3 py-2 rounded-lg text-xs outline-none"
            style="background: var(--bg-app); border: 1px solid var(--border-subtle); color: var(--text-primary)"
          />
        </div>
      </div>

      <div class="grid grid-cols-1 sm:grid-cols-2 md:grid-cols-4 gap-3 text-sm">
        <div class="space-y-1">
          <span class="block text-xs" style="color: var(--text-secondary)">目标 Plex 音乐库</span>
          <select
            v-if="plexSections.length"
            v-model="plexForm.section_id"
            class="w-full px-3 py-2 rounded-lg text-xs outline-none"
            style="background: var(--bg-app); border: 1px solid var(--border-subtle); color: var(--text-primary)"
          >
            <option value="">请选择音乐库...</option>
            <option v-for="sec in plexSections" :key="sec.id" :value="sec.id">
              {{ sec.title }} (#{{ sec.id }})
            </option>
          </select>
          <input
            v-else
            v-model="plexForm.section_id"
            placeholder="点上方「拉取音乐库」或填 ID"
            class="em-input w-full px-3 py-2 rounded-lg text-xs outline-none"
            style="background: var(--bg-app); border: 1px solid var(--border-subtle); color: var(--text-primary)"
          />
        </div>

        <div class="space-y-1">
          <span class="block text-xs" style="color: var(--text-secondary)">Plex 歌单名称</span>
          <input
            v-model="plexForm.playlist_name"
            placeholder="今日每日推荐"
            class="em-input w-full px-3 py-2 rounded-lg text-xs outline-none"
            style="background: var(--bg-app); border: 1px solid var(--border-subtle); color: var(--text-primary)"
          />
        </div>

        <div class="space-y-1">
          <span class="block text-xs" style="color: var(--text-secondary)">临时存放子目录 (/music/...)</span>
          <input
            v-model="plexForm.staging_subdir"
            placeholder="_DailyRecommend"
            class="em-input w-full px-3 py-2 rounded-lg text-xs outline-none"
            style="background: var(--bg-app); border: 1px solid var(--border-subtle); color: var(--text-primary)"
          />
        </div>

        <div class="space-y-1">
          <span class="block text-xs" style="color: var(--text-secondary)">落地音质</span>
          <select
            v-model="plexForm.quality"
            class="w-full px-3 py-2 rounded-lg text-xs outline-none"
            style="background: var(--bg-app); border: 1px solid var(--border-subtle); color: var(--text-primary)"
          >
            <option value="320k">HQ 320K（推荐 · 省空间）</option>
            <option value="auto">最高可用（优先 FLAC）</option>
            <option value="flac">指定 FLAC 无损</option>
          </select>
        </div>
      </div>

      <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-2.5 text-xs pt-1">
        <label class="flex items-center gap-2 cursor-pointer" style="color: var(--text-secondary)">
          <input v-model="plexForm.auto_sync_daily" type="checkbox" class="w-4 h-4 shrink-0" />
          <span>每天 06:05 自动同步到 Plex</span>
        </label>
        <label class="flex items-center gap-2 cursor-pointer" style="color: var(--text-secondary)">
          <input v-model="plexForm.promote_rated" type="checkbox" class="w-4 h-4 shrink-0" />
          <span>Plexamp 点赞/≥3星自动移入主曲库</span>
        </label>
        <label class="flex items-center gap-2 cursor-pointer" style="color: var(--text-secondary)">
          <input v-model="plexForm.auto_cleanup" type="checkbox" class="w-4 h-4 shrink-0" />
          <span>次日自动清理未收藏临时文件</span>
        </label>
        <label class="flex items-center gap-2 cursor-pointer" style="color: var(--text-secondary)">
          <input v-model="plexForm.auto_empty_trash" type="checkbox" class="w-4 h-4 shrink-0" />
          <span>清空 Plex 回收站（仅限专用库）</span>
        </label>
        <label class="flex items-center gap-2 cursor-pointer" style="color: var(--text-secondary)">
          <input v-model="plexForm.auto_allow_partial" type="checkbox" class="w-4 h-4 shrink-0" />
          <span>定时同步缺少量曲目时自动发布（≥80%）</span>
        </label>
        <p class="text-xs" style="color: var(--text-secondary)">
          定时同步会先换源，再用备用歌曲补位。发布失败后每隔 30 分钟重试，最多 3 次。手动同步保留原曲目。
        </p>
      </div>

      <!-- Live sync progress or last sync summary -->
      <div
        v-if="plexStatus.running || plexStatus.message || plexServerName"
        class="p-3 rounded-xl space-y-2 text-xs"
        style="background: var(--bg-app); border: 1px solid var(--border-subtle)"
      >
        <div class="flex flex-wrap items-center justify-between gap-2">
          <span
            :style="{
              color:
                plexStatus.stage === 'partial'
                  ? 'var(--amber)'
                  : plexStatus.error
                  ? 'var(--danger)'
                  : 'var(--text-primary)',
            }"
          >
            {{ plexStatus.message || (plexServerName ? `已连接：${plexServerName}` : "") }}
          </span>
          <span v-if="plexStatus.last_sync_at" class="text-[11px]" style="color: var(--text-muted)">
            最近同步：{{ plexStatus.last_sync_at }}
          </span>
        </div>
        <div
          v-if="!plexStatus.running && plexStatus.last_result && plexStatus.last_result.total > 0"
          class="flex flex-wrap gap-2 text-[11px]"
          style="color: var(--text-secondary)"
        >
          <span class="px-2 py-0.5 rounded-md" style="background: var(--bg-panel)">
            准备：{{ plexStatus.last_result.prepared ?? 0 }}/{{ plexStatus.last_result.total }}
          </span>
          <span v-if="plexStatus.last_result.replacements" class="px-2 py-0.5">
            备用歌曲补位 {{ plexStatus.last_result.replacements }} 首
          </span>
          <span class="px-2 py-0.5 rounded-md" style="background: var(--bg-panel)">
            Plex 扫描：{{ plexStatus.last_result.matched_in_plex ?? 0 }}
          </span>
          <span class="px-2 py-0.5 rounded-md" style="background: var(--bg-panel)">
            歌单已验证入列：{{ plexStatus.last_result.verified_in_playlist ?? 0 }}
          </span>
          <div v-if="Object.keys(plexStatus.last_result.source_issues || {}).length" class="w-full">
            音源异常（含已换源的尝试）
            <span v-for="(count, reason) in plexStatus.last_result.source_issues" :key="reason" class="mr-2">
              {{ reason }} {{ count }} 次
            </span>
            <span v-if="plexStatus.last_result.kw_deprioritized">本次同步已优先使用其他音源</span>
          </div>
        </div>
        <div
          v-if="
            !plexStatus.running &&
            plexStatus.stage === 'error' &&
            plexStatus.last_result?.run_id &&
            (plexStatus.last_result?.prepared || 0) > 0 &&
            (plexStatus.last_result?.partial_prepare_blocked || plexStatus.last_result?.partial_scan_blocked)
          "
          class="p-2.5 rounded-lg flex flex-wrap items-center justify-between gap-2"
          style="background: var(--amber-soft); color: var(--amber)"
        >
          <div class="space-y-0.5 text-[11px]">
            <div v-if="plexStatus.last_result?.partial_scan_blocked" class="font-medium">
              Plex 扫描不完整：已扫入 {{ plexStatus.last_result.matched_in_plex }}/{{ plexStatus.last_result.prepared }} 首，缺失
              {{ plexStatus.last_result.plex_unscanned ?? Math.max(0, (plexStatus.last_result.prepared || 0) - (plexStatus.last_result.matched_in_plex || 0)) }} 首
            </div>
            <div v-else class="font-medium">
              准备不完整：已准备 {{ plexStatus.last_result.prepared }}/{{ plexStatus.last_result.total }} 首，缺失
              {{ Math.max(0, (plexStatus.last_result.total || 0) - (plexStatus.last_result.prepared || 0)) }} 首
            </div>
            <div style="opacity: 0.9">
              {{
                plexForm.auto_cleanup
                  ? "仅发布已准备/已扫入的歌曲会替换旧歌单，并在成功后清理往期未收藏的旧批次文件（定时同步在开启「缺少量曲目自动发布」且达成率 ≥80% 时会自动发布）。"
                  : "仅发布已准备/已扫入的歌曲会替换旧歌单，当前已关闭自动清理，往期批次文件将保留（定时同步在开启「缺少量曲目自动发布」且达成率 ≥80% 时会自动发布）。"
              }}
            </div>
          </div>
          <button
            type="button"
            @click="triggerPlexSync(true)"
            class="px-3 py-1.5 rounded-lg text-xs font-medium shrink-0"
            style="background: var(--bg-panel); color: var(--amber); border: 1px solid currentColor"
          >
            {{ plexStatus.last_result?.partial_scan_blocked ? "仅发布已扫入的歌曲" : "仅发布已准备好的歌曲" }}
          </button>
        </div>
        <div v-if="plexStatus.running && plexStatus.total > 0" class="w-full h-1.5 rounded-full overflow-hidden" style="background: var(--bg-panel)">
          <div
            class="h-full em-progress-fill rounded-full transition-all duration-300"
            :style="{ width: `${Math.min(100, Math.round((plexStatus.progress / plexStatus.total) * 100))}%` }"
          />
        </div>
      </div>

      <div class="flex flex-wrap items-center justify-between gap-2 pt-1">
        <span class="text-[11px]" style="color: var(--text-muted)">
          建议在 Plex 中新建一个独立音乐库指向 <code>/music/{{ plexForm.staging_subdir || "_DailyRecommend" }}</code>（或直接选主音乐库）
        </span>
        <div class="flex flex-wrap gap-2">
          <button type="button" @click="savePlexConfig" class="btn-ghost px-3.5 py-2 text-xs">保存 Plex 配置</button>
          <button
            type="button"
            @click="triggerPlexSync(false)"
            :disabled="plexStatus.running"
            class="btn-primary px-4 py-2 text-xs"
          >
            {{ plexStatus.running ? "正在同步..." : "立即同步今日推荐到 Plex" }}
          </button>
        </div>
      </div>

      <!-- Daily Rule-Based Style Playlists -->
      <div class="pt-4 mt-2 space-y-3" style="border-top: 1px solid var(--border-subtle)">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h3 class="text-sm font-semibold">Plex 风格播放列表（严格按规则重建）</h3>
            <p class="text-[11px] mt-0.5" style="color: var(--text-secondary)">
              自动扫描主音乐库（跳过每日推荐暂存与失效条目），按流派/语种/艺人规则重建 14 个风格歌单
            </p>
          </div>
          <label class="inline-flex items-center gap-2 text-xs cursor-pointer select-none">
            <span style="color: var(--text-secondary)">每天 06:15 自动重建</span>
            <input v-model="plexStyleForm.auto_sync" @change="savePlexStyleConfig" type="checkbox" class="w-4 h-4" />
          </label>
        </div>

        <div
          v-if="plexStyleStatus.running || plexStyleStatus.message"
          class="p-3 rounded-xl flex flex-wrap items-center justify-between gap-2 text-xs"
          style="background: var(--bg-app); border: 1px solid var(--border-subtle)"
        >
          <span :style="{ color: plexStyleStatus.error ? 'var(--danger)' : 'var(--text-primary)' }">
            {{ plexStyleStatus.message }}
          </span>
          <span v-if="plexStyleStatus.last_sync_at" class="text-[11px]" style="color: var(--text-muted)">
            最近重建：{{ plexStyleStatus.last_sync_at }}
          </span>
        </div>

        <div
          v-if="plexStylePreview && plexStylePreview.playlists?.length"
          class="p-3 rounded-xl space-y-2 text-[11px]"
          style="background: var(--bg-app); border: 1px solid var(--border-subtle)"
        >
          <div class="flex flex-wrap items-center justify-between gap-2" style="color: var(--text-secondary)">
            <span>预览：主库有效 {{ plexStylePreview.alive_tracks }} 首（跳过暂存 {{ plexStylePreview.skipped_daily }} · 失效 {{ plexStylePreview.skipped_deleted }}）</span>
            <button type="button" @click="plexStylePreview = null" class="underline">收起</button>
          </div>
          <div class="grid grid-cols-2 sm:grid-cols-3 md:grid-cols-4 gap-1.5">
            <div
              v-for="item in plexStylePreview.playlists"
              :key="item.name"
              class="px-2 py-1.5 rounded-lg"
              style="background: var(--bg-panel)"
            >
              <div class="font-medium truncate">{{ item.name }}</div>
              <div style="color: var(--text-muted)">
                {{ item.old_count }} → {{ item.new_count }}
                <span v-if="item.added_count" style="color: var(--accent)"> +{{ item.added_count }}</span>
                <span v-if="item.removed_count" style="color: var(--amber)"> -{{ item.removed_count }}</span>
                <span v-if="item.order_changed" style="color: var(--amber)"> · 仅顺序变化</span>
              </div>
              <div v-if="item.has_conflict" class="text-[10px]" style="color: var(--danger)">
                同名未归属冲突（ID: {{ (item.unmanaged_conflict_ids || []).join(", ") }}）· 保留不删
              </div>
            </div>
          </div>
        </div>

        <div class="flex flex-wrap justify-end gap-2">
          <button
            type="button"
            @click="loadPlexStylePreview"
            :disabled="loadingStylePreview || plexStyleStatus.running"
            class="btn-ghost px-3.5 py-2 text-xs"
          >
            {{ loadingStylePreview ? "检查中..." : "预览风格变更" }}
          </button>
          <button
            type="button"
            @click="triggerPlexStyleSync"
            :disabled="plexStyleStatus.running"
            class="btn-primary px-4 py-2 text-xs"
          >
            {{ plexStyleStatus.running ? "正在重建..." : "立即按规则重建风格歌单" }}
          </button>
        </div>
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
  subsonic_enabled: false,
  subsonic_username: "",
  subsonic_password: "",
  subsonic_has_password: false,
  subsonic_using_default_password: false,
});
const newPassword = ref("");
const showSubsonicPassword = ref(false);
const subsonicServerUrl = computed(() => (typeof window !== "undefined" ? window.location.origin : ""));

const plexForm = reactive({
  enabled: false,
  url: "",
  token: "",
  token_masked: "",
  has_token: false,
  section_id: "",
  playlist_name: "今日每日推荐",
  staging_subdir: "_DailyRecommend",
  quality: "320k",
  promote_rated: true,
  auto_cleanup: true,
  auto_empty_trash: false,
  auto_sync_daily: true,
  auto_allow_partial: false,
});
const plexSections = ref<Array<{ id: string; title: string; locations: string[] }>>([]);
const plexServerName = ref("");
const testingPlex = ref(false);
const plexStatus = reactive({
  running: false,
  stage: "idle",
  progress: 0,
  total: 0,
  message: "",
  last_sync_at: "",
  last_result: {} as Record<string, any>,
  error: "",
});
let plexPollTimer: number | undefined;

const plexStyleForm = reactive({ auto_sync: false, section_id: "" });
const plexStyleStatus = reactive({
  running: false,
  stage: "idle",
  message: "",
  last_sync_at: "",
  last_result: {} as Record<string, any>,
  error: "",
});
const plexStylePreview = ref<any>(null);
const loadingStylePreview = ref(false);
let plexStylePollTimer: number | undefined;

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
  form.subsonic_enabled = Boolean(res.subsonic_enabled);
  form.subsonic_username = res.subsonic_username || "";
  form.subsonic_password = "";
  form.subsonic_has_password = Boolean(res.subsonic_has_password);
  form.subsonic_using_default_password = Boolean(res.subsonic_using_default_password);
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
  if (form.subsonic_enabled && (!uname || (!pw && !form.subsonic_has_password))) {
    app.notify("启用 Subsonic 接口前请先填写专用用户名和密码", "warning");
    return;
  }
  const payload: Record<string, any> = {
    subsonic_enabled: form.subsonic_enabled,
  };
  if (uname) payload.subsonic_username = uname;
  if (pw) payload.subsonic_password = pw;
  try {
    const res = await api.put("/api/settings", payload);
    form.subsonic_enabled = Boolean(res.subsonic_enabled);
    form.subsonic_username = res.subsonic_username || uname;
    form.subsonic_password = "";
    form.subsonic_has_password = Boolean(res.subsonic_has_password);
    form.subsonic_using_default_password = Boolean(res.subsonic_using_default_password);
    app.notify("Subsonic 客户端接入配置已保存", "success");
  } catch (e: any) {
    app.notify(e?.message || "保存 Subsonic 配置失败", "error");
  }
}

function applyPlexPayload(data: any) {
  if (data?.config) {
    const c = data.config;
    plexForm.enabled = Boolean(c.enabled);
    plexForm.url = c.url || "";
    plexForm.token = "";
    plexForm.token_masked = c.token_masked || "";
    plexForm.has_token = Boolean(c.has_token);
    plexForm.section_id = c.section_id || "";
    plexForm.playlist_name = c.playlist_name || "今日每日推荐";
    plexForm.staging_subdir = c.staging_subdir || "_DailyRecommend";
    plexForm.quality = c.quality || "320k";
    plexForm.promote_rated = c.promote_rated !== false;
    plexForm.auto_cleanup = c.auto_cleanup !== false;
    plexForm.auto_empty_trash = Boolean(c.auto_empty_trash);
    plexForm.auto_sync_daily = c.auto_sync_daily !== false;
    plexForm.auto_allow_partial = Boolean(c.auto_allow_partial);
  }
  if (data?.status) {
    Object.assign(plexStatus, data.status);
    if (plexStatus.running) startPlexPolling();
  }
}

async function loadPlexConfig() {
  try {
    const res = await api.get("/api/plex/config");
    applyPlexPayload(res);
  } catch {
    // ignore
  }
}

function startPlexPolling() {
  if (plexPollTimer) return;
  plexPollTimer = window.setInterval(async () => {
    try {
      const st = await api.get("/api/plex/status");
      Object.assign(plexStatus, st);
      if (!st.running) {
        clearInterval(plexPollTimer);
        plexPollTimer = undefined;
        if (st.stage === "partial") {
          app.notify(st.message || `Plex 同步部分成功：${st.error}`, "info");
        } else if (st.error) {
          app.notify(`Plex 同步失败：${st.error}`, "error");
        } else if (st.message) {
          app.notify(st.message, "success");
        }
      }
    } catch {
      clearInterval(plexPollTimer);
      plexPollTimer = undefined;
    }
  }, 1500);
}

async function testPlex() {
  testingPlex.value = true;
  try {
    const res = await api.post("/api/plex/test", {
      url: plexForm.url.trim(),
      token: plexForm.token.trim(),
    });
    if (!res.ok) {
      app.notify(res.error || "连接 Plex 失败", "error");
      return;
    }
    plexServerName.value = res.server_name || "Plex";
    plexSections.value = res.sections || [];
    if (!plexForm.section_id && plexSections.value.length === 1) {
      plexForm.section_id = plexSections.value[0].id;
    }
    app.notify(`已连接 ${plexServerName.value}，发现 ${plexSections.value.length} 个音乐库`, "success");
  } catch (e: any) {
    app.notify(e?.message || "连接 Plex 失败", "error");
  } finally {
    testingPlex.value = false;
  }
}

async function savePlexConfig(): Promise<boolean> {
  const payload: Record<string, any> = {
    enabled: plexForm.enabled,
    url: plexForm.url.trim(),
    section_id: plexForm.section_id.trim(),
    playlist_name: plexForm.playlist_name.trim() || "今日每日推荐",
    staging_subdir: plexForm.staging_subdir.trim() || "_DailyRecommend",
    quality: plexForm.quality,
    promote_rated: plexForm.promote_rated,
    auto_cleanup: plexForm.auto_cleanup,
    auto_empty_trash: plexForm.auto_empty_trash,
    auto_sync_daily: plexForm.auto_sync_daily,
    auto_allow_partial: plexForm.auto_allow_partial,
  };
  if (plexForm.token.trim()) {
    payload.token = plexForm.token.trim();
  }
  try {
    const res = await api.put("/api/plex/config", payload);
    applyPlexPayload(res);
    app.notify("Plex 同步配置已保存", "success");
    return true;
  } catch (e: any) {
    app.notify(e?.message || "保存 Plex 配置失败", "error");
    return false;
  }
}

async function triggerPlexSync(allowPartial = false) {
  try {
    // Abort sync immediately if saving draft config fails (P0-01)
    const saved = await savePlexConfig();
    if (!saved) return;
    const qs = allowPartial ? "?allow_partial=true" : "";
    const res = await api.post(`/api/plex/sync${qs}`);
    if (res.status) Object.assign(plexStatus, res.status);
    plexStatus.running = true;
    startPlexPolling();
    app.notify(
      allowPartial ? "已开始仅发布已准备好的歌曲到 Plex" : "已开始后台同步今日推荐到 Plex",
      "info"
    );
  } catch (e: any) {
    app.notify(e?.message || "启动同步失败", "error");
  }
}

async function loadPlexStyleConfig() {
  try {
    const res = await api.get("/api/plex/styles/config");
    if (res?.config) {
      plexStyleForm.auto_sync = Boolean(res.config.auto_sync);
      plexStyleForm.section_id = res.config.section_id || "";
    }
    if (res?.status) {
      Object.assign(plexStyleStatus, res.status);
      if (plexStyleStatus.running) startPlexStylePolling();
    }
  } catch {
    // ignore
  }
}

async function savePlexStyleConfig() {
  try {
    const res = await api.put("/api/plex/styles/config", {
      auto_sync: plexStyleForm.auto_sync,
      section_id: plexStyleForm.section_id,
    });
    if (res?.config) {
      plexStyleForm.auto_sync = Boolean(res.config.auto_sync);
      plexStyleForm.section_id = res.config.section_id || "";
    }
    app.notify("风格歌单自动重建配置已保存", "success");
  } catch (e: any) {
    app.notify(e?.message || "保存风格歌单配置失败", "error");
  }
}

async function loadPlexStylePreview() {
  loadingStylePreview.value = true;
  try {
    plexStylePreview.value = await api.get("/api/plex/styles/preview");
  } catch (e: any) {
    app.notify(e?.message || "预览失败", "error");
  } finally {
    loadingStylePreview.value = false;
  }
}

function startPlexStylePolling() {
  if (plexStylePollTimer) return;
  plexStylePollTimer = window.setInterval(async () => {
    try {
      const st = await api.get("/api/plex/styles/status");
      Object.assign(plexStyleStatus, st);
      if (!st.running) {
        clearInterval(plexStylePollTimer);
        plexStylePollTimer = undefined;
        plexStylePreview.value = null;
        if (st.error) {
          app.notify(`风格歌单重建部分失败：${st.error}`, "error");
        } else if (st.message) {
          app.notify(st.message, "success");
        }
      }
    } catch {
      clearInterval(plexStylePollTimer);
      plexStylePollTimer = undefined;
    }
  }, 1500);
}

async function triggerPlexStyleSync() {
  try {
    const res = await api.post("/api/plex/styles/sync");
    if (res?.status) Object.assign(plexStyleStatus, res.status);
    plexStyleStatus.running = true;
    startPlexStylePolling();
    app.notify("已开始后台按规则重建 Plex 风格歌单", "info");
  } catch (e: any) {
    app.notify(e?.message || "启动重建失败", "error");
  }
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
  await Promise.all([app.fetchSources(), loadSettings(), loadPlexConfig(), loadPlexStyleConfig()]);
  for (const s of app.sources) {
    draftUrls[s.name] = s.api_base_url || "";
  }
});

onUnmounted(() => {
  if (qrTimer) clearInterval(qrTimer);
  if (plexPollTimer) clearInterval(plexPollTimer);
  if (plexStylePollTimer) clearInterval(plexStylePollTimer);
});
</script>
