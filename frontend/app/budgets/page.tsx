"use client";

import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Trash2, Wallet } from "lucide-react";
import apiClient from "@/lib/api";
import { formatINR } from "@/lib/format";
import { formatDate } from "@/lib/utils";
import { useCategories } from "@/hooks/useCategories";
import type { BudgetLine, BudgetsResponse } from "@/types";

function monthLabel(ym: string) {
  const [y, m] = ym.split("-").map(Number);
  return new Date(y, m - 1, 1).toLocaleDateString("en-IN", { month: "long", year: "numeric" });
}

const STATE: Record<BudgetLine["state"], { label: string; bar: string; text: string }> = {
  over: { label: "Over", bar: "bg-red-500", text: "text-red-700" },
  on_pace_over: { label: "On pace to go over", bar: "bg-amber-500", text: "text-amber-700" },
  ok: { label: "On track", bar: "bg-green-500", text: "text-green-700" },
  partial: { label: "Too early to tell", bar: "bg-gray-400", text: "text-gray-600" },
};

function BudgetRow({
  b,
  onSave,
  onDelete,
  busy,
}: {
  b: BudgetLine;
  onSave: (limit: number) => void;
  onDelete: () => void;
  busy: boolean;
}) {
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState(String(b.monthly_limit));
  const s = STATE[b.state];
  return (
    <li className="py-3">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <p className="font-medium text-gray-900">{b.category}</p>
        <p className="text-sm tabular-nums text-gray-700">
          {formatINR(b.spent)} <span className="text-gray-400">of</span>{" "}
          {editing ? (
            <input
              autoFocus
              inputMode="decimal"
              value={draft}
              onChange={(e) => setDraft(e.target.value.replace(/[^\d.]/g, ""))}
              onKeyDown={(e) => {
                if (e.key === "Enter" && Number(draft) > 0) {
                  onSave(Number(draft));
                  setEditing(false);
                }
                if (e.key === "Escape") setEditing(false);
              }}
              onBlur={() => setEditing(false)}
              className="w-24 rounded border border-gray-300 bg-white px-1.5 py-0.5 text-sm text-gray-900"
            />
          ) : (
            <button onClick={() => setEditing(true)} className="font-medium text-blue-700 hover:underline">
              {formatINR(b.monthly_limit)}
            </button>
          )}
        </p>
      </div>
      <div className="mt-1.5 h-2 overflow-hidden rounded-full bg-gray-100">
        <div className={`h-full ${s.bar}`} style={{ width: `${Math.min(100, b.pct)}%` }} />
      </div>
      <div className="mt-1 flex flex-wrap items-center justify-between gap-2 text-xs">
        <span className={`font-medium ${s.text}`}>
          {s.label}
          {b.state === "over" && ` by ${formatINR(-b.remaining)}`}
          {b.state === "ok" && b.remaining > 0 && ` · ${formatINR(b.remaining)} left`}
          {b.projected !== null && b.state !== "over" && ` · heading for ${formatINR(b.projected)}`}
          {b.split_off > 0 && (
            <span className="font-normal text-gray-500"> · your share ({formatINR(b.split_off)} split off)</span>
          )}
        </span>
        <span className="flex items-center gap-2 text-gray-500">
          {b.typical !== null && <>usually {formatINR(b.typical)}/mo</>}
          <button
            onClick={onDelete}
            disabled={busy}
            className="text-gray-400 hover:text-red-600 disabled:opacity-50"
            aria-label={`Remove ${b.category} budget`}
          >
            <Trash2 className="h-3.5 w-3.5" />
          </button>
        </span>
      </div>
    </li>
  );
}

export default function BudgetsPage() {
  const qc = useQueryClient();
  const { categories } = useCategories();
  const [month, setMonth] = useState<string | null>(null);
  const [newCat, setNewCat] = useState("");
  const [newLimit, setNewLimit] = useState("");

  const { data, isLoading, error } = useQuery<BudgetsResponse>({
    queryKey: ["budgets", month],
    queryFn: async () =>
      (await apiClient.get("/api/budgets", { params: month ? { month } : {} })).data,
  });

  const refresh = () => {
    qc.invalidateQueries({ queryKey: ["budgets"] });
    qc.invalidateQueries({ queryKey: ["alerts"] });
  };
  const save = useMutation({
    mutationFn: async (v: { category_id: string; monthly_limit: number }) =>
      (await apiClient.put("/api/budgets", v)).data,
    onSuccess: () => {
      setNewCat("");
      setNewLimit("");
      refresh();
    },
  });
  const remove = useMutation({
    mutationFn: async (categoryId: string) =>
      (await apiClient.delete(`/api/budgets/${categoryId}`)).data,
    onSuccess: refresh,
  });

  const budgeted = new Set((data?.budgets ?? []).map((b) => b.category_id));
  const choices = (categories ?? [])
    .filter((c) => !budgeted.has(c.id))
    .sort((a, b) => a.name.localeCompare(b.name));
  const totalLimit = (data?.budgets ?? []).reduce((s, b) => s + b.monthly_limit, 0);
  const totalSpent = (data?.budgets ?? []).reduce((s, b) => s + b.spent, 0);

  return (
    <div className="mx-auto max-w-3xl space-y-6 p-4 sm:p-6">
      <header className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h1 className="flex items-center gap-2 text-2xl font-semibold text-gray-900">
            <Wallet className="h-6 w-6 text-gray-700" /> Budgets
          </h1>
          {data?.month && (
            <p className="mt-1 text-sm text-gray-600">
              {monthLabel(data.month)}
              {data.covered_through && !data.complete && (
                <> · data through {formatDate(data.covered_through)} so far</>
              )}
              {data.complete && <> · full month</>}
            </p>
          )}
        </div>
        {data && data.months_available.length > 1 && (
          <select
            value={data.month ?? ""}
            onChange={(e) => setMonth(e.target.value)}
            className="rounded-lg border border-gray-300 bg-white px-2 py-1.5 text-sm text-gray-900"
            aria-label="Month"
          >
            {[...data.months_available].reverse().map((m) => (
              <option key={m} value={m}>
                {monthLabel(m)}
              </option>
            ))}
          </select>
        )}
      </header>

      {isLoading && <p className="text-sm text-gray-500">Loading…</p>}
      {error && (
        <p className="rounded-lg bg-red-50 px-3 py-2 text-sm text-red-700">
          Couldn&apos;t load budgets. If you just updated Tally, the database may need migration 012.
        </p>
      )}

      {data && data.budgets.length > 0 && (
        <section>
          <p className="text-sm text-gray-700">
            {formatINR(totalSpent)} of {formatINR(totalLimit)} across your budgets
          </p>
          <ul className="mt-2 divide-y divide-gray-100 rounded-xl border border-gray-200 bg-white px-4">
            {data.budgets.map((b) => (
              <BudgetRow
                key={b.category_id}
                b={b}
                busy={save.isPending || remove.isPending}
                onSave={(limit) => save.mutate({ category_id: b.category_id, monthly_limit: limit })}
                onDelete={() => remove.mutate(b.category_id)}
              />
            ))}
          </ul>
        </section>
      )}

      <section className="rounded-xl border border-gray-200 bg-white p-4">
        <h2 className="font-semibold text-gray-900">Add a budget</h2>
        {data && data.suggestions.length > 0 && (
          <div className="mt-2 flex flex-wrap gap-2">
            {data.suggestions.map((s) => (
              <button
                key={s.category_id}
                onClick={() => {
                  setNewCat(s.category_id);
                  setNewLimit(String(Math.ceil(s.typical / 500) * 500));
                }}
                className="rounded-full border border-gray-200 bg-gray-50 px-2.5 py-1 text-xs text-gray-700 hover:bg-gray-100"
              >
                {s.category} · usually {formatINR(s.typical)}
              </button>
            ))}
          </div>
        )}
        <div className="mt-3 flex flex-wrap gap-2">
          <select
            value={newCat}
            onChange={(e) => setNewCat(e.target.value)}
            className="min-w-0 flex-1 rounded-lg border border-gray-300 bg-white px-2 py-1.5 text-sm text-gray-900"
            aria-label="Category"
          >
            <option value="">Category…</option>
            {choices.map((c) => (
              <option key={c.id} value={c.id}>
                {c.name}
              </option>
            ))}
          </select>
          <input
            inputMode="decimal"
            value={newLimit}
            onChange={(e) => setNewLimit(e.target.value.replace(/[^\d.]/g, ""))}
            placeholder="₹ per month"
            className="w-32 rounded-lg border border-gray-300 bg-white px-2 py-1.5 text-sm text-gray-900 placeholder:text-gray-400"
          />
          <button
            onClick={() => save.mutate({ category_id: newCat, monthly_limit: Number(newLimit) })}
            disabled={!newCat || !(Number(newLimit) > 0) || save.isPending}
            className="rounded-lg bg-blue-600 px-3 py-1.5 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-50"
          >
            Set budget
          </button>
        </div>
        <p className="mt-2 text-xs text-gray-500">
          Sub-categories count toward their parent. Going over — or heading there with most of
          the month covered — raises an alert.
        </p>
      </section>
    </div>
  );
}
