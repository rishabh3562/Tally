"use client";

import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import apiClient from "@/lib/api";
import { formatINR } from "@/lib/format";
import type { CounterpartiesResponse, TransactionListItem } from "@/types";

/** Money you paid -> "split with" (their share is owed to you).
 *  Money you received -> "paid back by" (squares up what they owed). */
export default function SplitModal({
  tx,
  onClose,
}: {
  tx: TransactionListItem;
  onClose: () => void;
}) {
  const qc = useQueryClient();
  const paid = tx.amount > 0;
  const total = Math.abs(tx.amount);
  const [personId, setPersonId] = useState("");
  const [share, setShare] = useState(String(Math.round(total / 2)));
  const [error, setError] = useState<string | null>(null);

  const { data } = useQuery<CounterpartiesResponse>({
    queryKey: ["counterparties", "people-picker"],
    queryFn: async () => (await apiClient.get("/api/counterparties")).data,
  });
  const persons = (data?.data ?? [])
    .filter((c) => c.kind !== "business")
    .sort((a, b) => a.name.localeCompare(b.name));

  const save = useMutation({
    mutationFn: async () =>
      paid
        ? (
            await apiClient.post("/api/ledger/split", {
              transaction_id: tx.id,
              counterparty_id: personId,
              their_share: Number(share),
            })
          ).data
        : (
            await apiClient.post("/api/ledger/settle", {
              transaction_id: tx.id,
              counterparty_id: personId,
            })
          ).data,
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["ledger"] });
      qc.invalidateQueries({ queryKey: ["alerts"] });
      onClose();
    },
    onError: (e: any) => setError(e?.response?.data?.detail ?? "Couldn't save."),
  });

  const field =
    "mt-1 w-full rounded-lg border border-gray-300 bg-white px-3 py-2 text-gray-900 placeholder:text-gray-400";
  const ok = personId && (!paid || (Number(share) > 0 && Number(share) <= total));

  return (
    <div
      className="fixed inset-0 z-50 flex items-end justify-center bg-black/40 sm:items-center sm:p-4"
      onClick={() => !save.isPending && onClose()}
    >
      <div
        className="w-full rounded-t-2xl bg-white p-5 shadow-xl sm:max-w-sm sm:rounded-xl"
        onClick={(e) => e.stopPropagation()}
      >
        <h3 className="text-lg font-bold text-gray-900">
          {paid ? "Split this payment" : "Someone paying you back?"}
        </h3>
        <p className="mb-4 text-sm text-gray-500">
          {tx.raw_merchant} · {formatINR(total)}
        </p>
        <label className="mb-3 block text-sm text-gray-700">
          {paid ? "Split with" : "Paid back by"}
          <select value={personId} onChange={(e) => setPersonId(e.target.value)} className={field}>
            <option value="">Choose a person…</option>
            {persons.map((p) => (
              <option key={p.id} value={p.id}>
                {p.name}
              </option>
            ))}
          </select>
        </label>
        {paid && (
          <label className="mb-3 block text-sm text-gray-700">
            Their share (₹)
            <input
              inputMode="decimal"
              value={share}
              onChange={(e) => setShare(e.target.value.replace(/[^\d.]/g, ""))}
              className={field}
            />
            <span className="mt-1 block text-xs text-gray-500">
              They&apos;ll owe you this until you record a repayment.
            </span>
          </label>
        )}
        {error && <p className="mb-3 text-sm text-red-600">{error}</p>}
        <div className="flex justify-end gap-2">
          <button
            onClick={onClose}
            className="rounded-lg px-4 py-2 text-gray-700 hover:bg-gray-100"
          >
            Cancel
          </button>
          <button
            onClick={() => save.mutate()}
            disabled={!ok || save.isPending}
            className="rounded-lg bg-blue-600 px-4 py-2 font-medium text-white hover:bg-blue-700 disabled:opacity-50"
          >
            {save.isPending ? "Saving…" : "Save"}
          </button>
        </div>
      </div>
    </div>
  );
}
