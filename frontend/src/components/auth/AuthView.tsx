import { useEffect, useState } from "react";
import { Activity, ShieldCheck } from "lucide-react";
import { api, ApiClientError } from "../../api/client";
import type { AuthUser } from "../../api/types";

export function AuthView({ onAuthenticated }: { onAuthenticated: (user: AuthUser) => void }) {
  const [mode, setMode] = useState<"login" | "register">("login");
  const [regPolicy, setRegPolicy] = useState<"OPEN" | "INVITE_ONLY" | "CLOSED">("OPEN");
  const [firstIsAdmin, setFirstIsAdmin] = useState(false);

  const [identifier, setIdentifier] = useState("");
  const [username, setUsername] = useState("");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [inviteCode, setInviteCode] = useState("");
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    api
      .getBootstrapStatus()
      .then((st) => {
        setRegPolicy(st.registration_mode);
        setFirstIsAdmin(st.first_user_becomes_admin);
        if (st.first_user_becomes_admin) {
          setMode("register");
        }
      })
      .catch(() => {});
  }, []);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setError("");
    setLoading(true);
    try {
      const user =
        mode === "login"
          ? await api.login(identifier, password)
          : await api.register({
              username,
              email,
              password,
              invite_code: inviteCode || undefined,
            });
      onAuthenticated(user);
    } catch (err) {
      setError(err instanceof ApiClientError ? err.message : "操作失败，请检查网络连接");
    } finally {
      setLoading(false);
    }
  };

  const canRegister = firstIsAdmin || regPolicy !== "CLOSED";

  return (
    <div className="flex min-h-screen items-center justify-center bg-[var(--qp-bg)] px-4">
      <div className="w-full max-w-md rounded-xl border border-[var(--qp-border)] bg-[var(--qp-surface)] p-6 shadow-xl">
        <div className="mb-6 flex items-center gap-3">
          <div className="flex h-10 w-10 items-center justify-center rounded-lg bg-blue-600 text-white">
            <Activity className="h-6 w-6" />
          </div>
          <div>
            <h1 className="text-xl font-bold tracking-tight">QPanel</h1>
            <p className="text-xs text-[var(--qp-muted)]">多市场行情与量化指标监控面板</p>
          </div>
        </div>

        {firstIsAdmin && (
          <div className="mb-4 flex items-start gap-2 rounded-lg border border-blue-500/30 bg-blue-500/10 p-3 text-xs text-blue-400">
            <ShieldCheck className="mt-0.5 h-4 w-4 shrink-0" />
            <span>全新实例初始化：首个注册账号将自动成为系统管理员。</span>
          </div>
        )}

        <div className="mb-5 grid grid-cols-2 rounded-lg bg-[var(--qp-surface-2)] p-1 text-sm">
          <button
            type="button"
            onClick={() => {
              setMode("login");
              setError("");
            }}
            className={`rounded-md py-1.5 font-medium transition ${
              mode === "login"
                ? "bg-[var(--qp-surface)] text-[var(--qp-text)] shadow-sm"
                : "text-[var(--qp-muted)]"
            }`}
          >
            账号登录
          </button>
          <button
            type="button"
            disabled={!canRegister}
            onClick={() => {
              setMode("register");
              setError("");
            }}
            className={`rounded-md py-1.5 font-medium transition ${
              mode === "register"
                ? "bg-[var(--qp-surface)] text-[var(--qp-text)] shadow-sm"
                : "text-[var(--qp-muted)] disabled:opacity-40"
            }`}
          >
            {regPolicy === "CLOSED" && !firstIsAdmin ? "已关闭注册" : "注册新账号"}
          </button>
        </div>

        {error && (
          <div className="mb-4 rounded-lg border border-red-500/30 bg-red-500/10 px-3 py-2 text-xs text-red-400">
            {error}
          </div>
        )}

        <form onSubmit={handleSubmit} className="space-y-4 text-sm">
          {mode === "login" ? (
            <div>
              <label className="mb-1 block text-xs text-[var(--qp-muted)]">用户名或邮箱</label>
              <input
                required
                value={identifier}
                onChange={(e) => setIdentifier(e.target.value)}
                placeholder="输入用户名或注册邮箱"
                className="w-full rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] px-3 py-2 outline-none focus:border-blue-500"
              />
            </div>
          ) : (
            <>
              <div>
                <label className="mb-1 block text-xs text-[var(--qp-muted)]">用户名</label>
                <input
                  required
                  value={username}
                  onChange={(e) => setUsername(e.target.value)}
                  placeholder="2~48 个字符，不含 @"
                  className="w-full rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] px-3 py-2 outline-none focus:border-blue-500"
                />
              </div>
              <div>
                <label className="mb-1 block text-xs text-[var(--qp-muted)]">电子邮箱</label>
                <input
                  required
                  type="email"
                  value={email}
                  onChange={(e) => setEmail(e.target.value)}
                  placeholder="you@example.com"
                  className="w-full rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] px-3 py-2 outline-none focus:border-blue-500"
                />
              </div>
              {!firstIsAdmin && regPolicy === "INVITE_ONLY" && (
                <div>
                  <label className="mb-1 block text-xs text-[var(--qp-muted)]">注册邀请码</label>
                  <input
                    required
                    value={inviteCode}
                    onChange={(e) => setInviteCode(e.target.value)}
                    placeholder="QP-..."
                    className="w-full rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] px-3 py-2 font-mono outline-none focus:border-blue-500"
                  />
                </div>
              )}
            </>
          )}

          <div>
            <label className="mb-1 block text-xs text-[var(--qp-muted)]">密码</label>
            <input
              required
              type="password"
              minLength={8}
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              placeholder="至少 8 位字符"
              className="w-full rounded-lg border border-[var(--qp-border)] bg-[var(--qp-bg)] px-3 py-2 outline-none focus:border-blue-500"
            />
          </div>

          <button
            type="submit"
            disabled={loading}
            className="w-full rounded-lg bg-blue-600 py-2.5 font-medium text-white transition hover:bg-blue-500 disabled:opacity-50"
          >
            {loading ? "正在提交..." : mode === "login" ? "进入看盘工作台" : "创建账号并进入"}
          </button>
        </form>
      </div>
    </div>
  );
}
