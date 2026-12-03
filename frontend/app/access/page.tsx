"use client";

import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  ArrowDown,
  ArrowUp,
  Check,
  Cpu,
  KeyRound,
  Plus,
  RefreshCw,
  ShieldCheck,
  Sparkles,
  Trash2,
  Users,
} from "lucide-react";
import apiClient from "@/lib/api";
import { CAP, ROLE_LABEL, can, useAccess, type MyAccess, type Role } from "@/lib/access";

// ---------------------------------------------------------------------------
// Types mirrored from /api/access
// ---------------------------------------------------------------------------
type AccessUser = {
  id: string;
  email: string | null;
  role: Role;
  source: "env" | "db" | "default";
  expires_at: string | null;
  note: string | null;
  is_me: boolean;
  editable: boolean;
};
type UsersResponse = { data: AccessUser[]; grantable_roles: Role[] };

type Health = {
  ok: number;
  failed: number;
  avg_ms: number | null;
  last_error: string | null;
  cooling_down_s: number;
  cooldown_reason: string | null;
};
type RotationStatus = {
  provider_order: string[];
  models: ({ id: string } & Health)[];
  order_overridden: boolean;
  owner_keys: ({ key: string } & Health)[];
  pro_keys: ({ key: string } & Health)[];
  gemini_keys: number;
};
type FreeModel = { id: string; name: string; context_length: number | null; json_mode: boolean; tools: boolean };
type KeyUsage = {
  key: string;
  error?: string;
  free_model_daily_requests?: { used: number; limit: number; remaining: number } | null;
};

const ROLE_STYLE: Record<Role, string> = {
  owner: "bg-purple-100 text-purple-800",
  admin: "bg-blue-100 text-blue-800",
  pro: "bg-emerald-100 text-emerald-800",
  free: "bg-gray-100 text-gray-700",
};

function RoleTag({ role }: { role: Role }) {
  return (
    <span className={`rounded-full px-2 py-0.5 text-xs font-medium ${ROLE_STYLE[role]}`}>
      {ROLE_LABEL[role]}
    </span>
  );
}

function errText(e: unknown, fallback: string) {
  return (e as any)?.response?.data?.detail ?? fallback;
}

// ---------------------------------------------------------------------------
// Everyone: my plan
// ---------------------------------------------------------------------------
function MyPlan({ me }: { me: MyAccess }) {
  const ai = me.ai;
  return (
    <section className="rounded-xl border border-gray-200 bg-white p-5">
      <div className="flex items-center gap-2">
        <ShieldCheck className="h-5 w-5 text-gray-700" aria-hidden="true" />
        <h2 className="text-lg font-semibold text-gray-900">Your plan</h2>
        <RoleTag role={me.role} />
      </div>
      <p className="mt-3 text-sm text-gray-700">
        <span className={ai.available ? "text-emerald-700" : "text-amber-700"}>{ai.message}</span>
        {ai.daily_limit !== null && (
          <span className="text-gray-600"> · {ai.used_today}/{ai.daily_limit} AI calls today</span>
        )}
        {me.expires_at && (
          <span className="text-gray-600"> · until {new Date(me.expires_at).toLocaleDateString()}</span>
        )}
      </p>
      {me.role === "free" && (
        <div className="mt-4 grid gap-3 md:grid-cols-2">
          <div className="rounded-lg border border-gray-200 p-4">
            <p className="font-medium text-gray-900">Free</p>
            <ul className="mt-2 space-y-1 text-sm text-gray-700">
              <li>Imports, dashboard, budgets, alerts, people</li>
              <li>Chat answers computed from your data</li>
              <li>Rule-based categorization</li>
            </ul>
          </div>
          <div className="rounded-lg border border-emerald-300 bg-emerald-50 p-4">
            <p className="flex items-center gap-1.5 font-medium text-emerald-900">
              <Sparkles className="h-4 w-4" aria-hidden="true" /> Pro
            </p>
            <ul className="mt-2 space-y-1 text-sm text-emerald-900">
              <li>AI chat that plans and checks its own figures</li>
              <li>AI insights narrative and event summaries</li>
              <li>AI categorization for merchants rules can&apos;t place</li>
            </ul>
            <p className="mt-3 text-sm text-emerald-800">
              Pro is granted by the owner for now — ask them to upgrade your account.
            </p>
          </div>
        </div>
      )}
    </section>
  );
}

// ---------------------------------------------------------------------------
// Owner / admin: who has what
// ---------------------------------------------------------------------------
function RoleRow({ u, grantable }: { u: AccessUser; grantable: Role[] }) {
  const qc = useQueryClient();
  const [role, setRole] = useState<Role>(u.role);
  const [days, setDays] = useState("");
  const save = useMutation({
    mutationFn: async () =>
      (
        await apiClient.put(`/api/access/users/${u.id}/role`, {
          role,
          expires_in_days: days ? Number(days) : null,
        })
      ).data,
    onSuccess: () => qc.invalidateQueries({ queryKey: ["access"] }),
  });
  const options = Array.from(new Set<Role>([u.role, ...grantable]));
  const changed = role !== u.role || Boolean(days);

  return (
    <li className="flex flex-col gap-2 py-3 md:flex-row md:items-center md:justify-between">
      <div className="min-w-0">
        <p className="truncate text-sm font-medium text-gray-900">
          {u.email ?? u.id} {u.is_me && <span className="text-gray-500">(you)</span>}
        </p>
        <p className="mt-0.5 flex flex-wrap items-center gap-2 text-xs text-gray-600">
          <RoleTag role={u.role} />
          {u.source === "env" && <span>set in server config</span>}
          {u.expires_at && <span>until {new Date(u.expires_at).toLocaleDateString()}</span>}
        </p>
      </div>
      {u.editable ? (
        <div className="flex flex-wrap items-center gap-2">
          <select
            value={role}
            onChange={(e) => setRole(e.target.value as Role)}
            className="rounded-lg border border-gray-300 bg-white px-2 py-1 text-sm text-gray-900"
            aria-label={`Role for ${u.email ?? u.id}`}
          >
            {options.map((r) => (
              <option key={r} value={r} className="text-gray-900">
                {ROLE_LABEL[r]}
              </option>
            ))}
          </select>
          {role !== "free" && (
            <input
              type="number"
              min={1}
              max={3650}
              value={days}
              onChange={(e) => setDays(e.target.value)}
              placeholder="days (blank = no end)"
              className="w-44 rounded-lg border border-gray-300 bg-white px-2 py-1 text-sm text-gray-900 placeholder:text-gray-400"
              aria-label="Expires after days"
            />
          )}
          <button
            onClick={() => save.mutate()}
            disabled={!changed || save.isPending}
            className="inline-flex items-center gap-1 rounded-lg bg-blue-600 px-3 py-1 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-50"
          >
            <Check className="h-4 w-4" aria-hidden="true" /> Save
          </button>
          {save.isError && <span className="text-xs text-red-600">{errText(save.error, "Couldn't save.")}</span>}
        </div>
      ) : (
        <span className="text-xs text-gray-500">{u.is_me ? "your own role" : "not yours to change"}</span>
      )}
    </li>
  );
}

function ManageRoles() {
  const { data, isLoading, isError, error } = useQuery<UsersResponse>({
    queryKey: ["access", "users"],
    queryFn: async () => (await apiClient.get("/api/access/users")).data,
  });
  return (
    <section className="rounded-xl border border-gray-200 bg-white p-5">
      <div className="flex items-center gap-2">
        <Users className="h-5 w-5 text-gray-700" aria-hidden="true" />
        <h2 className="text-lg font-semibold text-gray-900">People &amp; plans</h2>
      </div>
      <p className="mt-1 text-sm text-gray-600">
        Free users keep the whole app; AI turns on with Pro. Pro uses the Pro key pool — never the
        owner&apos;s keys.
      </p>
      {isLoading && <p className="mt-4 text-sm text-gray-600">Loading…</p>}
      {isError && <p className="mt-4 text-sm text-red-600">{errText(error, "Couldn't load users.")}</p>}
      {data && (
        <ul className="mt-2 divide-y divide-gray-100">
          {data.data.map((u) => (
            <RoleRow key={`${u.id}-${u.role}-${u.expires_at}`} u={u} grantable={data.grantable_roles} />
          ))}
        </ul>
      )}
    </section>
  );
}

// ---------------------------------------------------------------------------
// Owner: model rotation
// ---------------------------------------------------------------------------
function HealthCell({ h }: { h: Health }) {
  if (h.cooling_down_s > 0)
    return (
      <span className="text-xs text-amber-700">
        resting {h.cooling_down_s}s · {h.cooldown_reason}
      </span>
    );
  return (
    <span className="text-xs text-gray-600">
      {h.ok} ok · {h.failed} failed{h.avg_ms !== null ? ` · ~${h.avg_ms}ms` : ""}
    </span>
  );
}

function ModelRotation() {
  const qc = useQueryClient();
  const status = useQuery<RotationStatus>({
    queryKey: ["access", "ai", "status"],
    queryFn: async () => (await apiClient.get("/api/access/ai/status")).data,
    refetchInterval: 15_000,
  });
  const keys = useQuery<{ data: KeyUsage[] }>({
    queryKey: ["access", "ai", "keys"],
    queryFn: async () => (await apiClient.get("/api/access/ai/keys")).data,
  });
  const [showFree, setShowFree] = useState(false);
  const free = useQuery<{ data: FreeModel[] }>({
    queryKey: ["access", "ai", "free"],
    queryFn: async () => (await apiClient.get("/api/access/ai/free-models")).data,
    enabled: showFree,
  });
  const setOrder = useMutation({
    mutationFn: async (models: string[]) => (await apiClient.put("/api/access/ai/models", { models })).data,
    onSuccess: (d) => qc.setQueryData(["access", "ai", "status"], d),
  });
  const test = useMutation({
    mutationFn: async () => (await apiClient.post("/api/access/ai/test")).data,
    onSuccess: (d) => qc.setQueryData(["access", "ai", "status"], d.status),
  });

  const models = status.data?.models.map((m) => m.id) ?? [];
  const move = (i: number, d: number) => {
    const next = [...models];
    const j = i + d;
    if (j < 0 || j >= next.length) return;
    [next[i], next[j]] = [next[j], next[i]];
    setOrder.mutate(next);
  };

  return (
    <section className="rounded-xl border border-gray-200 bg-white p-5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <Cpu className="h-5 w-5 text-gray-700" aria-hidden="true" />
          <h2 className="text-lg font-semibold text-gray-900">AI models (owner)</h2>
        </div>
        <div className="flex items-center gap-2">
          <button
            onClick={() => test.mutate()}
            disabled={test.isPending}
            className="inline-flex items-center gap-1 rounded-lg border border-gray-300 bg-white px-3 py-1 text-sm text-gray-800 hover:bg-gray-50 disabled:opacity-50"
          >
            <RefreshCw className={`h-4 w-4 ${test.isPending ? "animate-spin" : ""}`} aria-hidden="true" />
            Test now
          </button>
          {status.data?.order_overridden && (
            <button
              onClick={() => setOrder.mutate([])}
              className="rounded-lg border border-gray-300 bg-white px-3 py-1 text-sm text-gray-800 hover:bg-gray-50"
            >
              Reset to config
            </button>
          )}
        </div>
      </div>
      <p className="mt-1 text-sm text-gray-600">
        Tried top to bottom. A model that&apos;s rate-limited, gone or returns nothing rests and the next
        one answers. Changes here last until the server restarts — make them permanent in
        OPENROUTER_MODELS.
      </p>
      {test.data && (
        <p className={`mt-2 text-sm ${test.data.ok ? "text-emerald-700" : "text-red-600"}`}>
          {test.data.ok ? `Answered in ${test.data.ms}ms: “${test.data.detail}”` : test.data.detail}
        </p>
      )}

      <ol className="mt-3 divide-y divide-gray-100">
        {status.data?.models.map((m, i) => (
          <li key={m.id} className="flex items-center justify-between gap-2 py-2">
            <div className="min-w-0">
              <p className="truncate font-mono text-sm text-gray-900">
                {i + 1}. {m.id}
              </p>
              <HealthCell h={m} />
            </div>
            <div className="flex flex-shrink-0 items-center gap-1">
              <button onClick={() => move(i, -1)} aria-label="Move up" className="rounded p-1 text-gray-700 hover:bg-gray-100">
                <ArrowUp className="h-4 w-4" />
              </button>
              <button onClick={() => move(i, 1)} aria-label="Move down" className="rounded p-1 text-gray-700 hover:bg-gray-100">
                <ArrowDown className="h-4 w-4" />
              </button>
              <button
                onClick={() => setOrder.mutate(models.filter((x) => x !== m.id))}
                disabled={models.length <= 1}
                aria-label="Remove from rotation"
                className="rounded p-1 text-gray-700 hover:bg-gray-100 disabled:opacity-40"
              >
                <Trash2 className="h-4 w-4" />
              </button>
            </div>
          </li>
        ))}
      </ol>

      <div className="mt-4 grid gap-3 md:grid-cols-2">
        <div className="rounded-lg bg-gray-50 p-3">
          <p className="flex items-center gap-1.5 text-sm font-medium text-gray-900">
            <KeyRound className="h-4 w-4" aria-hidden="true" /> Owner keys
          </p>
          <ul className="mt-1 space-y-1">
            {status.data?.owner_keys.map((k) => {
              const u = keys.data?.data.find((x) => x.key === k.key);
              const d = u?.free_model_daily_requests;
              return (
                <li key={k.key} className="text-xs text-gray-700">
                  <span className="font-mono">{k.key}</span> · <HealthCell h={k} />
                  {d && (
                    <span className="text-gray-600">
                      {" "}· free today {d.used}/{d.limit}
                    </span>
                  )}
                </li>
              );
            })}
          </ul>
          <p className="mt-1 text-xs text-gray-500">
            Gemini keys: {status.data?.gemini_keys ?? 0} · order: {status.data?.provider_order.join(" → ")}
          </p>
        </div>
        <div className="rounded-lg bg-gray-50 p-3">
          <p className="text-sm font-medium text-gray-900">Pro key pool</p>
          <p className="mt-1 text-xs text-gray-700">
            {status.data?.pro_keys.length
              ? `${status.data.pro_keys.length} key(s) configured`
              : "Empty — Pro users see “AI temporarily unavailable” until PRO_OPENROUTER_API_KEYS is set."}
          </p>
        </div>
      </div>

      <div className="mt-4">
        <button
          onClick={() => setShowFree((v) => !v)}
          className="text-sm font-medium text-blue-700 hover:underline"
        >
          {showFree ? "Hide" : "Browse"} live free models on OpenRouter
        </button>
        {showFree && free.isLoading && <p className="mt-2 text-sm text-gray-600">Loading…</p>}
        {showFree && free.isError && <p className="mt-2 text-sm text-red-600">{errText(free.error, "Couldn't load.")}</p>}
        {showFree && free.data && (
          <ul className="mt-2 max-h-72 divide-y divide-gray-100 overflow-y-auto rounded-lg border border-gray-200">
            {free.data.data.map((m) => (
              <li key={m.id} className="flex items-center justify-between gap-2 px-3 py-2">
                <div className="min-w-0">
                  <p className="truncate font-mono text-xs text-gray-900">{m.id}</p>
                  <p className="text-xs text-gray-600">
                    {m.context_length ? `${Math.round(m.context_length / 1000)}k ctx` : ""}
                    {m.json_mode ? " · JSON" : ""}
                    {m.tools ? " · tools" : ""}
                  </p>
                </div>
                {models.includes(m.id) ? (
                  <span className="text-xs text-gray-500">in rotation</span>
                ) : (
                  <button
                    onClick={() => setOrder.mutate([...models, m.id])}
                    className="inline-flex items-center gap-1 rounded-lg border border-gray-300 bg-white px-2 py-0.5 text-xs text-gray-800 hover:bg-gray-50"
                  >
                    <Plus className="h-3 w-3" aria-hidden="true" /> Add
                  </button>
                )}
              </li>
            ))}
          </ul>
        )}
      </div>
    </section>
  );
}

export default function AccessPage() {
  const { data: me, isLoading, isError } = useAccess();
  return (
    <div className="mx-auto max-w-4xl space-y-6">
      <h1 className="text-2xl font-bold text-gray-900 md:text-4xl">Plan &amp; access</h1>
      {isLoading && <p className="text-sm text-gray-600">Loading…</p>}
      {isError && <p className="text-sm text-red-600">Couldn&apos;t load your access details.</p>}
      {me && <MyPlan me={me} />}
      {can(me, CAP.ROLES_VIEW) && <ManageRoles />}
      {can(me, CAP.AI_MODELS_MANAGE) && <ModelRotation />}
    </div>
  );
}
