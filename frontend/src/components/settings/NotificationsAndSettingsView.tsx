import { useEffect, useState } from "react";
import { KeyRound, Pencil, Plus, Power, RefreshCw, Save, Send, Shield, Trash2 } from "lucide-react";
import { api, ApiClientError } from "../../api/client";
import type {
  AuthUser,
  ChannelPresetType,
  NotificationLogItem,
  WebhookChannelItem,
} from "../../api/types";

const PRESET_LABELS: Record<ChannelPresetType, string> = {
  FEISHU_CARD: "飞书交互卡片",
  FEISHU_TEXT: "飞书纯文本",
  TELEGRAM: "Telegram",
  PUSHPLUS: "PushPlus",
  BARK: "Bark",
  MARKDOWN: "通用 Markdown",
  CUSTOM_JSON: "自定义 JSON",
};

const DEFAULT_CHANNEL_NAMES: Record<ChannelPresetType, string> = {
  FEISHU_CARD: "飞书盯盘机器人",
  FEISHU_TEXT: "飞书纯文本通知",
  TELEGRAM: "Telegram 盯盘通知",
  PUSHPLUS: "PushPlus 微信通知",
  BARK: "Bark 手机推送",
  MARKDOWN: "群机器人通知",
  CUSTOM_JSON: "自定义 Webhook",
};

const DEDICATED_PRESETS = new Set<ChannelPresetType>(["TELEGRAM", "PUSHPLUS", "BARK"]);

const CUSTOM_JSON_EXAMPLE = JSON.stringify(
  {
    title: "{{title}}",
    body: "{{summary}}\n触发阶段：{{stage_label}} ({{triggered_at}})",
    group: "QPanel",
  },
  null,
  2
);

export function NotificationLogsView({ alertTick = 0 }: { alertTick?: number }) {
  const [logs, setLogs] = useState<NotificationLogItem[]>([]);
  const [loading, setLoading] = useState(false);

  const loadLogs = () => {
    setLoading(true);
    api
      .listNotificationLogs()
      .then(setLogs)
      .catch(() => {})
      .finally(() => setLoading(false));
  };

  useEffect(() => {
    loadLogs();
  }, [alertTick]);

  return (
    <div className="mx-auto max-w-5xl space-y-4 p-4 md:p-6">
      <div className="flex items-center justify-between gap-3">
        <div>
          <h2 className="text-base font-bold">通知记录</h2>
        </div>
        <button
          type="button"
          onClick={loadLogs}
          className="flex items-center gap-1.5 rounded-lg border border-[var(--qp-border)] bg-[var(--qp-surface)] px-3 py-1.5 text-xs font-medium hover:border-blue-500/50"
        >
          <RefreshCw className={`h-3.5 w-3.5 ${loading ? "animate-spin text-blue-500" : ""}`} />
          <span>刷新记录</span>
        </button>
      </div>

      <div className="space-y-2.5">
        {logs.length === 0 ? (
          <div className="rounded-xl border border-[var(--qp-border)] bg-[var(--qp-surface)] p-12 text-center text-xs text-[var(--qp-muted)]">
            暂无历史触发通知记录。
          </div>
        ) : (
          logs.map((log) => (
            <div
              key={log.id}
              className="rounded-xl border border-[var(--qp-border)] bg-[var(--qp-surface)] p-4 text-xs"
            >
              <div className="mb-1.5 flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  <span
                    className={`rounded px-2 py-0.5 font-medium ${
                      log.stage === "INTRADAY" ? "qp-badge-warning" : "qp-badge-positive"
                    }`}
                  >
                    {log.stage === "INTRADAY" ? "盘中实时" : "收盘确认"}
                  </span>
                  {log.is_batch_digest && (
                    <span className="rounded bg-blue-500/15 px-2 py-0.5 text-blue-500 dark:text-blue-400">
                      批量汇总 ({log.item_count}项)
                    </span>
                  )}
                  <span className="text-sm font-semibold">{log.title}</span>
                </div>

                <div className="flex items-center gap-2 font-mono text-[11px] text-[var(--qp-muted)]">
                  <span>通道: {log.channel_name}</span>
                  <span
                    className={
                      log.status === "SENT"
                        ? "text-emerald-500 dark:text-emerald-400"
                        : log.status === "FAILED"
                          ? "text-red-400"
                          : "text-amber-500"
                    }
                  >
                    {log.status}
                    {log.error_code ? ` (${log.error_code})` : ""}
                  </span>
                  <span>{log.created_at.slice(0, 19).replace("T", " ")}</span>
                </div>
              </div>
              <pre className="whitespace-pre-wrap font-sans text-[var(--qp-muted)]">
                {log.summary_text}
              </pre>
            </div>
          ))
        )}
      </div>
    </div>
  );
}

export function SettingsView({ user }: { user: AuthUser }) {
  const [channels, setChannels] = useState<WebhookChannelItem[]>([]);
  const [editingId, setEditingId] = useState<number | null>(null);
  const [editingOrigPreset, setEditingOrigPreset] = useState<ChannelPresetType | null>(null);
  const [chName, setChName] = useState("飞书盯盘机器人");
  const [presetType, setPresetType] = useState<ChannelPresetType>("FEISHU_CARD");
  const [httpMethod, setHttpMethod] = useState<"POST" | "PUT" | "GET">("POST");
  const [url, setUrl] = useState("");
  const [urlPlaceholder, setUrlPlaceholder] = useState(
    "https://open.feishu.cn/open-apis/bot/v2/hook/..."
  );
  const [secret, setSecret] = useState("");
  const [editingSecretMasked, setEditingSecretMasked] = useState("");
  const [clearSecret, setClearSecret] = useState(false);
  const [tgChatId, setTgChatId] = useState("");
  const [tgApiBaseUrl, setTgApiBaseUrl] = useState("");
  const [tgThreadId, setTgThreadId] = useState("");
  const [ppTopic, setPpTopic] = useState("");
  const [barkServerUrl, setBarkServerUrl] = useState("");
  const [headersText, setHeadersText] = useState("");
  const [singleTpl, setSingleTpl] = useState("");
  const [batchTpl, setBatchTpl] = useState("");
  const [isEnabled, setIsEnabled] = useState(true);

  const [msg, setMsg] = useState("");
  const [err, setErr] = useState("");

  // Admin state
  const [regMode, setRegMode] = useState<"OPEN" | "INVITE_ONLY" | "CLOSED">("OPEN");
  const [syncInterval, setSyncInterval] = useState<number>(3);
  const [syncIntervalDraft, setSyncIntervalDraft] = useState<string>("3");
  const [quotas, setQuotas] = useState<Record<string, number>>({
    max_watch_items: 300,
    max_groups: 20,
    max_formulas: 50,
    max_alert_rules: 100,
    max_webhooks: 5,
  });
  const [invitations, setInvitations] = useState<
    Array<{
      id: number;
      code_hint: string;
      used_by: number | null;
      is_revoked: boolean;
      expires_at: string;
    }>
  >([]);
  const [newInvite, setNewInvite] = useState<string>("");
  const [syncingCatalog, setSyncingCatalog] = useState(false);

  const reload = () => {
    api.listChannels().then(setChannels).catch(() => {});
    if (user.role === "ADMIN") {
      api
        .getAdminSettings()
        .then((s) => {
          setRegMode(s.registration_mode);
          setSyncInterval(s.intraday_sync_interval_sec);
          setSyncIntervalDraft(String(s.intraday_sync_interval_sec));
          if (s.quotas) setQuotas((prev) => ({ ...prev, ...s.quotas }));
          if (s.invitations) setInvitations(s.invitations);
        })
        .catch(() => {});
    }
  };

  useEffect(() => {
    reload();
  }, [user.role]);

  const resetChannelForm = () => {
    setEditingId(null);
    setEditingOrigPreset(null);
    setChName("飞书盯盘机器人");
    setPresetType("FEISHU_CARD");
    setHttpMethod("POST");
    setUrl("");
    setUrlPlaceholder("https://open.feishu.cn/open-apis/bot/v2/hook/...");
    setSecret("");
    setEditingSecretMasked("");
    setClearSecret(false);
    setTgChatId("");
    setTgApiBaseUrl("");
    setTgThreadId("");
    setPpTopic("");
    setBarkServerUrl("");
    setHeadersText("");
    setSingleTpl("");
    setBatchTpl("");
    setIsEnabled(true);
  };

  const handleEditChannel = (c: WebhookChannelItem) => {
    setEditingId(c.id);
    setEditingOrigPreset(c.preset_type);
    setChName(c.name);
    setPresetType(c.preset_type);
    setHttpMethod((c.http_method as "POST" | "PUT" | "GET") || "POST");
    setUrl("");
    setUrlPlaceholder(`保持原加密地址不变 (${c.url_masked})，需更换时输入新 URL`);
    setSecret("");
    setEditingSecretMasked(c.secret_masked || "");
    setClearSecret(false);
    setTgChatId(c.params?.chat_id != null ? String(c.params.chat_id) : "");
    setTgApiBaseUrl(c.params?.api_base_url != null ? String(c.params.api_base_url) : "");
    setTgThreadId(c.params?.message_thread_id != null ? String(c.params.message_thread_id) : "");
    setPpTopic(c.params?.topic != null ? String(c.params.topic) : "");
    setBarkServerUrl(c.params?.server_url != null ? String(c.params.server_url) : "");
    setHeadersText(
      c.headers && Object.keys(c.headers).length > 0 ? JSON.stringify(c.headers) : ""
    );
    setSingleTpl(c.single_template || "");
    setBatchTpl(c.batch_template || "");
    setIsEnabled(c.is_enabled);
    setErr("");
    setMsg("");
  };

  const handleSaveChannel = async (e: React.FormEvent) => {
    e.preventDefault();
    setErr("");
    setMsg("");
    const isDedicated = DEDICATED_PRESETS.has(presetType);
    let parsedHeaders: Record<string, string> = {};
    if (!isDedicated && headersText.trim()) {
      try {
        const obj = JSON.parse(headersText.trim());
        if (typeof obj !== "object" || obj === null || Array.isArray(obj)) {
          throw new Error("bad");
        }
        parsedHeaders = obj as Record<string, string>;
      } catch {
        setErr('自定义请求头须为合法 JSON 对象，例如 {"Authorization": "Bearer xxx"}');
        return;
      }
    }

    let channelParams: Record<string, unknown> | undefined;
    if (presetType === "TELEGRAM") {
      channelParams = {
        chat_id: tgChatId.trim(),
        api_base_url: tgApiBaseUrl.trim() || undefined,
        message_thread_id: tgThreadId.trim() || undefined,
      };
    } else if (presetType === "PUSHPLUS") {
      channelParams = {
        topic: ppTopic.trim() || undefined,
      };
    } else if (presetType === "BARK") {
      channelParams = {
        server_url: barkServerUrl.trim() || undefined,
      };
    }

    try {
      await api.saveChannel({
        id: editingId ?? undefined,
        name: chName,
        preset_type: presetType,
        http_method: isDedicated ? "POST" : httpMethod,
        url: isDedicated ? undefined : url.trim() || undefined,
        secret: clearSecret ? undefined : secret.trim() || undefined,
        clear_secret: isDedicated ? false : clearSecret,
        params: channelParams,
        headers: parsedHeaders,
        single_template: presetType === "CUSTOM_JSON" ? singleTpl : "",
        batch_template: presetType === "CUSTOM_JSON" ? batchTpl : "",
        is_enabled: isEnabled,
      });
      resetChannelForm();
      setMsg(editingId !== null ? "通知渠道配置已更新" : "通知渠道已加密保存");
      reload();
    } catch (error) {
      setErr(error instanceof ApiClientError ? error.message : "保存失败");
    }
  };

  const handleToggleChannel = async (c: WebhookChannelItem) => {
    try {
      await api.saveChannel({
        id: c.id,
        name: c.name,
        preset_type: c.preset_type,
        http_method: c.http_method,
        params: c.params,
        headers: c.headers,
        single_template: c.single_template,
        batch_template: c.batch_template,
        is_enabled: !c.is_enabled,
      });
      reload();
    } catch (error) {
      setErr(error instanceof ApiClientError ? error.message : "切换通道状态失败");
    }
  };

  const handleTest = async (id: number) => {
    setErr("");
    setMsg("");
    try {
      const res = await api.testChannel(id);
      setMsg(res.message);
    } catch (error) {
      setErr(error instanceof ApiClientError ? error.message : "测试发送失败");
    }
  };

  const handleSaveQuotasAndInterval = async (e: React.FormEvent) => {
    e.preventDefault();
    setErr("");
    setMsg("");
    const parsedInterval = Number.parseInt(syncIntervalDraft.trim(), 10);
    const clampedInterval = Number.isFinite(parsedInterval)
      ? Math.min(3600, Math.max(3, parsedInterval))
      : syncInterval || 3;
    setSyncInterval(clampedInterval);
    setSyncIntervalDraft(String(clampedInterval));
    try {
      await api.updateAdminSettings({
        quotas,
        intraday_sync_interval_sec: clampedInterval,
      });
      setMsg("系统配额与盘中同步间隔已保存生效");
      reload();
    } catch (error) {
      setErr(error instanceof ApiClientError ? error.message : "保存系统设置失败");
    }
  };

  return (
    <div className="mx-auto max-w-5xl space-y-6 p-4 text-xs md:p-6">
      {(msg || err) && (
        <div
          className={`rounded-lg border px-4 py-2.5 ${
            err
              ? "border-red-500/30 bg-red-500/10 text-red-400"
              : "border-emerald-500/30 bg-emerald-500/10 text-emerald-500 dark:text-emerald-400"
          }`}
        >
          {err || msg}
        </div>
      )}

      {/* Pluggable Multi-Channel Notification Configuration */}
      <section className="space-y-4 rounded-xl border border-[var(--qp-border)] bg-[var(--qp-surface)] p-5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h3 className="text-sm font-bold">
              {editingId !== null ? `编辑通知渠道 #${editingId}` : "消息通知渠道"}
            </h3>
          </div>
          {editingId !== null && (
            <button
              type="button"
              onClick={resetChannelForm}
              className="rounded-lg border border-[var(--qp-border)] px-3 py-1 text-[var(--qp-muted)] hover:text-[var(--qp-text)]"
            >
              取消编辑
            </button>
          )}
        </div>

        <form onSubmit={handleSaveChannel} className="grid grid-cols-1 gap-3 md:grid-cols-2">
          <div>
            <label className="mb-1 block text-[var(--qp-muted)]">通道名称</label>
            <input
              required
              value={chName}
              onChange={(e) => setChName(e.target.value)}
              className="w-full rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] px-3 py-2"
            />
          </div>
          <div className={DEDICATED_PRESETS.has(presetType) ? "" : "grid grid-cols-3 gap-2"}>
            <div className={DEDICATED_PRESETS.has(presetType) ? "" : "col-span-2"}>
              <label className="mb-1 block text-[var(--qp-muted)]">渠道类型</label>
              <select
                value={presetType}
                onChange={(e) => {
                  const next = e.target.value as ChannelPresetType;
                  const prevDefault = DEFAULT_CHANNEL_NAMES[presetType];
                  const incompatibleFamily =
                    presetType !== next &&
                    (DEDICATED_PRESETS.has(presetType) || DEDICATED_PRESETS.has(next));
                  setPresetType(next);
                  if (incompatibleFamily) {
                    setSecret("");
                    setClearSecret(false);
                  }
                  if (editingId === null && (!chName.trim() || chName === prevDefault)) {
                    setChName(DEFAULT_CHANNEL_NAMES[next]);
                  }
                  if (next === "CUSTOM_JSON" && !singleTpl) {
                    setSingleTpl(CUSTOM_JSON_EXAMPLE);
                  }
                }}
                className="w-full rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] px-3 py-2"
              >
                <option value="FEISHU_CARD">飞书交互卡片</option>
                <option value="FEISHU_TEXT">飞书纯文本</option>
                <option value="TELEGRAM">Telegram</option>
                <option value="PUSHPLUS">PushPlus</option>
                <option value="BARK">Bark</option>
                <option value="MARKDOWN">通用 Markdown</option>
                <option value="CUSTOM_JSON">自定义 JSON</option>
              </select>
            </div>
            {!DEDICATED_PRESETS.has(presetType) && (
              <div>
                <label className="mb-1 block text-[var(--qp-muted)]">HTTP 方法</label>
                <select
                  value={httpMethod}
                  onChange={(e) => setHttpMethod(e.target.value as "POST" | "PUT" | "GET")}
                  className="w-full rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] px-2.5 py-2 font-mono"
                >
                  <option value="POST">POST</option>
                  <option value="PUT">PUT</option>
                  <option value="GET">GET</option>
                </select>
              </div>
            )}
          </div>

          {presetType === "TELEGRAM" && (
            <>
              <div>
                <label className="mb-1 block text-[var(--qp-muted)]">Bot Token</label>
                <input
                  type="password"
                  required={editingId === null || editingOrigPreset !== "TELEGRAM"}
                  value={secret}
                  onChange={(e) => setSecret(e.target.value)}
                  placeholder={
                    editingId !== null && editingOrigPreset === "TELEGRAM"
                      ? `留空保持原密钥不变${editingSecretMasked ? ` (${editingSecretMasked})` : ""}`
                      : "123456789:ABCdefGHIjklMNOpqrsTUVwxyz"
                  }
                  className="w-full rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] px-3 py-2 font-mono"
                />
              </div>
              <div>
                <label className="mb-1 block text-[var(--qp-muted)]">Chat ID</label>
                <input
                  required
                  value={tgChatId}
                  onChange={(e) => setTgChatId(e.target.value)}
                  placeholder="-1001234567890 或 @channel_name"
                  className="w-full rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] px-3 py-2 font-mono"
                />
              </div>
              <div>
                <label className="mb-1 block text-[var(--qp-muted)]">API 地址</label>
                <input
                  value={tgApiBaseUrl}
                  onChange={(e) => setTgApiBaseUrl(e.target.value)}
                  placeholder="https://api.telegram.org"
                  className="w-full rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] px-3 py-2 font-mono"
                />
              </div>
              <div>
                <label className="mb-1 block text-[var(--qp-muted)]">话题 ID</label>
                <input
                  value={tgThreadId}
                  onChange={(e) => setTgThreadId(e.target.value)}
                  placeholder="选填，群组子话题正整数 ID"
                  className="w-full rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] px-3 py-2 font-mono"
                />
              </div>
            </>
          )}

          {presetType === "PUSHPLUS" && (
            <>
              <div>
                <label className="mb-1 block text-[var(--qp-muted)]">Token</label>
                <input
                  type="password"
                  required={editingId === null || editingOrigPreset !== "PUSHPLUS"}
                  value={secret}
                  onChange={(e) => setSecret(e.target.value)}
                  placeholder={
                    editingId !== null && editingOrigPreset === "PUSHPLUS"
                      ? `留空保持原密钥不变${editingSecretMasked ? ` (${editingSecretMasked})` : ""}`
                      : "输入 PushPlus Token"
                  }
                  className="w-full rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] px-3 py-2 font-mono"
                />
              </div>
              <div>
                <label className="mb-1 block text-[var(--qp-muted)]">群组编码</label>
                <input
                  value={ppTopic}
                  onChange={(e) => setPpTopic(e.target.value)}
                  placeholder="选填，一对多 topic 编码"
                  className="w-full rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] px-3 py-2 font-mono"
                />
              </div>
            </>
          )}

          {presetType === "BARK" && (
            <>
              <div>
                <label className="mb-1 block text-[var(--qp-muted)]">Device Key</label>
                <input
                  type="password"
                  required={editingId === null || editingOrigPreset !== "BARK"}
                  value={secret}
                  onChange={(e) => setSecret(e.target.value)}
                  placeholder={
                    editingId !== null && editingOrigPreset === "BARK"
                      ? `留空保持原密钥不变${editingSecretMasked ? ` (${editingSecretMasked})` : ""}`
                      : "输入 Bark 设备密钥"
                  }
                  className="w-full rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] px-3 py-2 font-mono"
                />
              </div>
              <div>
                <label className="mb-1 block text-[var(--qp-muted)]">服务地址</label>
                <input
                  value={barkServerUrl}
                  onChange={(e) => setBarkServerUrl(e.target.value)}
                  placeholder="https://api.day.app"
                  className="w-full rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] px-3 py-2 font-mono"
                />
              </div>
            </>
          )}

          {!DEDICATED_PRESETS.has(presetType) && (
            <>
              <div>
                <label className="mb-1 block text-[var(--qp-muted)]">Webhook URL</label>
                <input
                  required={
                    editingId === null ||
                    editingOrigPreset === null ||
                    DEDICATED_PRESETS.has(editingOrigPreset)
                  }
                  value={url}
                  onChange={(e) => setUrl(e.target.value)}
                  placeholder={
                    editingId !== null &&
                    editingOrigPreset !== null &&
                    !DEDICATED_PRESETS.has(editingOrigPreset)
                      ? urlPlaceholder
                      : "https://open.feishu.cn/open-apis/bot/v2/hook/..."
                  }
                  className="w-full rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] px-3 py-2 font-mono"
                />
              </div>
              <div>
                <div className="mb-1 flex items-center justify-between">
                  <label className="text-[var(--qp-muted)]">签名密钥 Secret</label>
                  {editingId !== null &&
                    editingOrigPreset !== null &&
                    !DEDICATED_PRESETS.has(editingOrigPreset) && (
                      <label className="flex items-center gap-1 text-[11px] text-amber-500">
                        <input
                          type="checkbox"
                          checked={clearSecret}
                          onChange={(e) => {
                            setClearSecret(e.target.checked);
                            if (e.target.checked) setSecret("");
                          }}
                        />
                        <span>清除已有密钥</span>
                      </label>
                    )}
                </div>
                <input
                  type="password"
                  disabled={clearSecret}
                  value={secret}
                  onChange={(e) => setSecret(e.target.value)}
                  placeholder={
                    editingId !== null &&
                    editingOrigPreset !== null &&
                    !DEDICATED_PRESETS.has(editingOrigPreset)
                      ? `留空保持原密钥不变${editingSecretMasked ? ` (${editingSecretMasked})` : ""}`
                      : "留空表示不启用签名"
                  }
                  className="w-full rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] px-3 py-2 font-mono disabled:opacity-50"
                />
              </div>

              <div className="md:col-span-2">
                <label className="mb-1 block text-[var(--qp-muted)]">自定义请求头 (JSON)</label>
                <input
                  value={headersText}
                  onChange={(e) => setHeadersText(e.target.value)}
                  placeholder='{"X-Custom-Source": "QPanel"}'
                  className="w-full rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] px-3 py-2 font-mono"
                />
              </div>

              {presetType === "CUSTOM_JSON" && (
                <>
                  <div>
                    <label className="mb-1 block text-[var(--qp-muted)]">单条消息模板</label>
                    <textarea
                      rows={3}
                      value={singleTpl}
                      onChange={(e) => setSingleTpl(e.target.value)}
                      placeholder={CUSTOM_JSON_EXAMPLE}
                      className="w-full rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] p-2.5 font-mono"
                    />
                  </div>
                  <div>
                    <label className="mb-1 block text-[var(--qp-muted)]">批量汇总模板</label>
                    <textarea
                      rows={3}
                      value={batchTpl}
                      onChange={(e) => setBatchTpl(e.target.value)}
                      placeholder='留空默认复用单条模板，例如 {"title": "{{title}}", "body": "{{summary}}"}'
                      className="w-full rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] p-2.5 font-mono"
                    />
                  </div>
                </>
              )}
            </>
          )}

          <div className="flex justify-end md:col-span-2">
            <button
              type="submit"
              className="flex items-center gap-1.5 rounded-lg bg-blue-600 px-4 py-2 font-medium text-white hover:bg-blue-500"
            >
              {editingId !== null ? <Save className="h-3.5 w-3.5" /> : <Plus className="h-3.5 w-3.5" />}
              <span>{editingId !== null ? "保存修改" : "添加通道"}</span>
            </button>
          </div>
        </form>

        {/* Saved Channels List */}
        {channels.length > 0 && (
          <div className="divide-y divide-[var(--qp-border)] rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)]">
            {channels.map((c) => {
              const isDedicated = DEDICATED_PRESETS.has(c.preset_type);
              const presetLabel = PRESET_LABELS[c.preset_type] || c.preset_type;
              return (
                <div key={c.id} className="flex flex-wrap items-center justify-between gap-2 px-4 py-3">
                  <div>
                    <div className="flex flex-wrap items-center gap-2 font-semibold">
                      <span>{c.name}</span>
                      <span className="rounded bg-blue-500/15 px-1.5 py-0.5 text-[10px] text-blue-500 dark:text-blue-400">
                        {isDedicated ? presetLabel : `${c.http_method} · ${presetLabel}`}
                      </span>
                      {c.has_secret && (
                        <span className="rounded bg-emerald-500/15 px-1.5 py-0.5 text-[10px] text-emerald-500 dark:text-emerald-400">
                          {isDedicated ? "密钥已加密" : "HMAC 加签"}
                        </span>
                      )}
                      <span
                        className={`rounded px-1.5 py-0.5 text-[10px] ${
                          c.is_enabled ? "qp-badge-positive" : "qp-badge-neutral"
                        }`}
                      >
                        {c.is_enabled ? "启用中" : "已停用"}
                      </span>
                    </div>
                    <div className="font-mono text-[11px] text-[var(--qp-muted)]">{c.url_masked}</div>
                  </div>
                  <div className="flex items-center gap-1.5">
                    <button
                      type="button"
                      onClick={() => handleTest(c.id)}
                      className="flex items-center gap-1 rounded border border-blue-500/40 bg-blue-500/10 px-2.5 py-1 text-blue-500 hover:bg-blue-500/20 dark:text-blue-400"
                    >
                      <Send className="h-3 w-3" />
                      <span>测试</span>
                    </button>
                    <button
                      type="button"
                      title={c.is_enabled ? "停用该通道" : "启用该通道"}
                      onClick={() => handleToggleChannel(c)}
                      className="rounded p-1.5 text-[var(--qp-muted)] hover:bg-[var(--qp-surface-2)] hover:text-[var(--qp-text)]"
                    >
                      <Power className="h-3.5 w-3.5" />
                    </button>
                    <button
                      type="button"
                      title="编辑通道"
                      onClick={() => handleEditChannel(c)}
                      className="rounded p-1.5 text-[var(--qp-muted)] hover:bg-[var(--qp-surface-2)] hover:text-[var(--qp-text)]"
                    >
                      <Pencil className="h-3.5 w-3.5" />
                    </button>
                    <button
                      type="button"
                      title="删除通道"
                      onClick={async () => {
                        await api.deleteChannel(c.id);
                        if (editingId === c.id) resetChannelForm();
                        reload();
                      }}
                      className="rounded p-1.5 text-[var(--qp-muted)] hover:bg-red-500/15 hover:text-red-400"
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                    </button>
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </section>

      {/* Admin Only Management Section */}
      {user.role === "ADMIN" && (
        <section className="space-y-4 rounded-xl border border-[var(--qp-border)] bg-[var(--qp-surface)] p-5">
          <div className="flex items-center gap-2">
            <Shield className="h-4 w-4 text-blue-500 dark:text-blue-400" />
            <h3 className="text-sm font-bold">系统管理员控制台</h3>
          </div>

          <div className="flex flex-wrap items-center justify-between gap-4 rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] p-4">
            <div className="font-semibold">注册策略</div>
            <div className="flex rounded-lg bg-[var(--qp-surface-2)] p-1">
              {(
                [
                  ["OPEN", "开放注册"],
                  ["INVITE_ONLY", "邀请码注册"],
                  ["CLOSED", "关闭注册"],
                ] as const
              ).map(([m, label]) => (
                <button
                  key={m}
                  type="button"
                  onClick={async () => {
                    await api.updateAdminSettings({ registration_mode: m });
                    setRegMode(m);
                    setMsg(`已切换注册策略为：${label}`);
                  }}
                  className={`rounded-md px-3 py-1.5 font-medium ${
                    regMode === m ? "bg-blue-600 text-white" : "text-[var(--qp-muted)]"
                  }`}
                >
                  {label}
                </button>
              ))}
            </div>
          </div>

          <form
            onSubmit={handleSaveQuotasAndInterval}
            className="space-y-3 rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] p-4"
          >
            <div className="flex items-center justify-between">
              <div className="font-semibold">用户配额与轮询间隔</div>
              <button
                type="submit"
                className="flex items-center gap-1 rounded-lg bg-blue-600 px-3 py-1.5 font-medium text-white hover:bg-blue-500"
              >
                <Save className="h-3.5 w-3.5" />
                <span>保存设置</span>
              </button>
            </div>
            <div className="grid grid-cols-2 gap-3 sm:grid-cols-6">
              {[
                ["max_watch_items", "自选上限"],
                ["max_groups", "分组上限"],
                ["max_formulas", "公式上限"],
                ["max_alert_rules", "预警上限"],
                ["max_webhooks", "通道上限"],
              ].map(([k, label]) => (
                <div key={k}>
                  <label className="mb-1 block text-[var(--qp-muted)]">{label}</label>
                  <input
                    type="number"
                    min={1}
                    max={5000}
                    value={quotas[k] ?? 10}
                    onChange={(e) =>
                      setQuotas((prev) => ({ ...prev, [k]: Math.max(1, Number(e.target.value) || 1) }))
                    }
                    className="w-full rounded border border-[var(--qp-border)] bg-[var(--qp-surface)] px-2 py-1.5 font-mono"
                  />
                </div>
              ))}
              <div>
                <label className="mb-1 block text-[var(--qp-muted)]">盘中轮询 (秒)</label>
                <input
                  type="number"
                  min={3}
                  max={3600}
                  value={syncIntervalDraft}
                  onChange={(e) => setSyncIntervalDraft(e.target.value.replace(/[^\d]/g, ""))}
                  onBlur={() => {
                    const parsed = Number.parseInt(syncIntervalDraft.trim(), 10);
                    const clamped = Number.isFinite(parsed)
                      ? Math.min(3600, Math.max(3, parsed))
                      : syncInterval || 3;
                    setSyncInterval(clamped);
                    setSyncIntervalDraft(String(clamped));
                  }}
                  className="w-full rounded border border-[var(--qp-border)] bg-[var(--qp-surface)] px-2 py-1.5 font-mono"
                />
              </div>
            </div>
          </form>

          <div className="space-y-3 rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] p-4">
            <div className="flex flex-wrap items-center justify-between gap-4">
              <div className="space-y-1">
                <div className="font-semibold">邀请码与代码表</div>
                {newInvite && (
                  <div className="font-mono text-emerald-500 dark:text-emerald-400">
                    最新生成邀请码（仅展示一次，请复制）：<strong>{newInvite}</strong>
                  </div>
                )}
              </div>
              <div className="flex flex-wrap items-center gap-2">
                <button
                  type="button"
                  onClick={async () => {
                    const inv = await api.createInvitation(7);
                    setNewInvite(inv.invite_code);
                    reload();
                  }}
                  className="flex items-center gap-1 rounded-lg border border-[var(--qp-border)] bg-[var(--qp-surface)] px-3 py-1.5 font-medium hover:border-blue-500"
                >
                  <KeyRound className="h-3.5 w-3.5" />
                  <span>生成 7 天邀请码</span>
                </button>
                <button
                  type="button"
                  disabled={syncingCatalog}
                  onClick={async () => {
                    setSyncingCatalog(true);
                    try {
                      const r = await api.syncCatalog();
                      setMsg(`成功从通达信同步全市场证券代码表：共 ${r.synced_securities} 只标的`);
                    } catch (e) {
                      setErr(e instanceof ApiClientError ? e.message : "同步失败");
                    } finally {
                      setSyncingCatalog(false);
                    }
                  }}
                  className="flex items-center gap-1 rounded-lg bg-blue-600 px-3 py-1.5 font-medium text-white hover:bg-blue-500 disabled:opacity-50"
                >
                  <RefreshCw className={`h-3.5 w-3.5 ${syncingCatalog ? "animate-spin" : ""}`} />
                  <span>同步通达信全市场代码表</span>
                </button>
              </div>
            </div>

            {invitations.length > 0 && (
              <div className="max-h-40 overflow-y-auto border-t border-[var(--qp-border)] pt-2">
                <table className="w-full text-left font-mono text-[11px]">
                  <thead>
                    <tr className="text-[var(--qp-muted)]">
                      <th className="py-1">邀请码摘要</th>
                      <th className="py-1">状态</th>
                      <th className="py-1 text-right">过期时间</th>
                    </tr>
                  </thead>
                  <tbody>
                    {invitations.slice(0, 15).map((inv) => (
                      <tr key={inv.id} className="border-t border-[var(--qp-border)]">
                        <td className="py-1">{inv.code_hint}</td>
                        <td className="py-1">
                          {inv.used_by !== null ? (
                            <span className="text-[var(--qp-muted)]">已使用 (UID #{inv.used_by})</span>
                          ) : inv.is_revoked ? (
                            <span className="text-red-400">已吊销</span>
                          ) : (
                            <span className="text-emerald-500 dark:text-emerald-400">有效可用</span>
                          )}
                        </td>
                        <td className="py-1 text-right text-[var(--qp-muted)]">
                          {inv.expires_at.slice(0, 16).replace("T", " ")}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        </section>
      )}
    </div>
  );
}
