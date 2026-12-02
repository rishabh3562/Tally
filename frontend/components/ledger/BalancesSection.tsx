"use client";

import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Scale, Trash2 } from "lucide-react";
import apiClient from "@/lib/api";
import { formatINR } from "@/lib/format";
import { formatDate } from "@/lib/utils";
import type { BalancesResponse, Counterparty } from "@/types";

/** Who owes whom — only from splits and settle-ups you recorded. */
export default function BalancesSection({ people }: { people: Counterparty[] }) {
  const qc = useQueryClient();
  const [open, setOpen] = useState<string | null>(null);
  const [adding, setAdding] = useState(false);
  const [form, setForm] = useState({
    counterparty_id: "",
    direction: "they_owe" as "they_owe" | "i_owe",
    amount: "",
    date: new Date().toISOString().slice(0, 10),
    note: "",
  });
  const [error, setError] = useState<string | null>(null);

  const { data } = useQuery<BalancesResponse>({
    queryKey: ["ledger"],
    queryFn: async () => (await apiClient.get("/api/ledger")).data,
  });

  const done = () => {
    qc.invalidateQueries({ queryKey: ["ledger"] });
    qc.invalidateQueries({ queryKey: ["alerts"] });
  };
  const addIou = useMutation({
    mutationFn: async () =>
      (
        await apiClient.post("/api/ledger/iou", {
          ...form,
          amount: Number(form.amount),
          note: form.note.trim() || null,
        })
      ).data,
    onSuccess: () => {
      setAdding(false);
      setError(null);
      setForm((f) => ({ ...f, amount: "", note: "" }));
      done();
    },
    onError: (e: any) => setError(e?.response?.data?.detail ?? "Couldn't save."),
  });
  const remove = useMutation({
    mutationFn: async (id: string) => (await apiClient.delete(`/api/ledger/${id}`)).data,
    onSuccess: done,
  });

  const persons = people
    .filter((p) => p.kind !== "business")
    .sort((a, b) => a.name.localeCompare(b.name));
  const balances = data?.people ?? [];
  const field =
    "rounded-lg border border-gray-300 bg-white px-2 py-1.5 text-sm text-gray-900 placeholder:text-gray-400";

  return (
    <section>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="flex items-center gap-2 text-lg font-semibold text-gray-900">
          <Scale className="h-5 w-5" /> Who owes whom
        </h2>
        <button
          onClick={() => setAdding((v) => !v)}
          className="rounded-lg border border-gray-200 bg-white px-2.5 py-1 text-xs font-medium text-gray-700 hover:bg-gray-50"
        >
          {adding ? "Cancel" : "+ Record without a payment"}
        </button>
      </div>
      <p className="text-sm text-gray-600">
        Only what you&apos;ve recorded. Split a payment or mark one as a repayment from the
        Transactions page.
        {data && (data.owed_to_you > 0 || data.you_owe > 0) && (
          <>
            {" "}
            <span className="font-medium text-green-700">
              Owed to you {formatINR(data.owed_to_you)}
            </span>
            {data.you_owe > 0 && (
              <span className="font-medium text-amber-700"> · You owe {formatINR(data.you_owe)}</span>
            )}
          </>
        )}
      </p>

      {adding && (
        <div className="mt-2 grid grid-cols-2 gap-2 rounded-xl border border-gray-200 bg-white p-3 sm:grid-cols-6">
          <select
            value={form.counterparty_id}
            onChange={(e) => setForm({ ...form, counterparty_id: e.target.value })}
            className={`${field} col-span-2`}
            aria-label="Person"
          >
            <option value="">Who?</option>
            {persons.map((p) => (
              <option key={p.id} value={p.id}>
                {p.name}
              </option>
            ))}
          </select>
          <select
            value={form.direction}
            onChange={(e) =>
              setForm({ ...form, direction: e.target.value as "they_owe" | "i_owe" })
            }
            className={`${field} col-span-2 sm:col-span-1`}
            aria-label="Direction"
          >
            <option value="they_owe">They owe me</option>
            <option value="i_owe">I owe them</option>
          </select>
          <input
            inputMode="decimal"
            value={form.amount}
            onChange={(e) => setForm({ ...form, amount: e.target.value.replace(/[^\d.]/g, "") })}
            placeholder="₹ amount"
            className={field}
          />
          <input
            type="date"
            value={form.date}
            onChange={(e) => setForm({ ...form, date: e.target.value })}
            className={field}
          />
          <input
            value={form.note}
            onChange={(e) => setForm({ ...form, note: e.target.value })}
            placeholder="What for? (e.g. electricity)"
            className={`${field} col-span-2 sm:col-span-5`}
          />
          <button
            onClick={() => addIou.mutate()}
            disabled={!form.counterparty_id || !(Number(form.amount) > 0) || addIou.isPending}
            className="col-span-2 rounded-lg bg-blue-600 px-3 py-1.5 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-50 sm:col-span-1"
          >
            Save
          </button>
          {error && <p className="col-span-2 text-sm text-red-600 sm:col-span-6">{error}</p>}
        </div>
      )}

      {balances.length > 0 && (
        <ul className="mt-2 divide-y divide-gray-100 rounded-xl border border-gray-200 bg-white px-4">
          {balances.map((p) => (
            <li key={p.counterparty_id} className="py-3">
              <button
                onClick={() => setOpen(open === p.counterparty_id ? null : p.counterparty_id)}
                className="flex w-full items-center justify-between gap-3 text-left"
              >
                <span className="font-medium text-gray-900">{p.name}</span>
                <span
                  className={`text-sm font-semibold tabular-nums ${
                    p.balance > 0 ? "text-green-700" : p.balance < 0 ? "text-amber-700" : "text-gray-500"
                  }`}
                >
                  {p.balance > 0
                    ? `owes you ${formatINR(p.balance)}`
                    : p.balance < 0
                      ? `you owe ${formatINR(-p.balance)}`
                      : "settled"}
                </span>
              </button>
              {open === p.counterparty_id && (
                <ul className="mt-2 space-y-1.5">
                  {p.entries.map((e) => (
                    <li key={e.id} className="flex items-center gap-2 text-xs text-gray-700">
                      <span className="w-20 shrink-0 text-gray-500">{formatDate(e.date)}</span>
                      <span className="min-w-0 flex-1 truncate">
                        {e.kind === "settlement" ? "Repayment" : "Split"}
                        {e.note ? ` — ${e.note}` : ""}
                      </span>
                      <span className="tabular-nums">
                        {e.amount > 0 ? "+" : "−"}
                        {formatINR(Math.abs(e.amount))}
                      </span>
                      <button
                        onClick={() => remove.mutate(e.id)}
                        disabled={remove.isPending}
                        className="text-gray-400 hover:text-red-600 disabled:opacity-50"
                        aria-label="Remove entry"
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </button>
                    </li>
                  ))}
                </ul>
              )}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
