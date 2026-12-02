"use client";

import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import apiClient from "@/lib/api";
import type { Category, CounterpartiesResponse } from "@/types";

/** Add a payment no statement has — rent paid in cash, a flatmate paying you
 *  back in cash. Picking a person files it under the name Tally already knows
 *  them by, so it counts toward them (and settles alerts about them). */
export default function AddPaymentModal({
  categories,
  onClose,
}: {
  categories: Category[];
  onClose: () => void;
}) {
  const qc = useQueryClient();
  const today = new Date().toISOString().slice(0, 10);
  const [direction, setDirection] = useState<"out" | "in">("out");
  const [date, setDate] = useState(today);
  const [amount, setAmount] = useState("");
  const [description, setDescription] = useState("");
  const [personId, setPersonId] = useState("");
  const [categoryId, setCategoryId] = useState("");
  const [note, setNote] = useState("");
  const [error, setError] = useState<string | null>(null);

  const { data: people } = useQuery<CounterpartiesResponse>({
    queryKey: ["counterparties", "people-picker"],
    queryFn: async () => (await apiClient.get("/api/counterparties")).data,
  });
  const persons = (people?.data ?? [])
    .filter((c) => c.kind !== "business")
    .sort((a, b) => a.name.localeCompare(b.name));

  const save = useMutation({
    mutationFn: async () =>
      (
        await apiClient.post("/api/transactions", {
          date,
          amount: Number(amount),
          direction,
          description:
            description.trim() || persons.find((p) => p.id === personId)?.name || "Cash",
          counterparty_id: personId || null,
          category_id: categoryId || null,
          note: note.trim() || null,
        })
      ).data,
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["transactions"] });
      onClose();
    },
    onError: (e: any) => setError(e?.response?.data?.detail ?? "Couldn't save. Try again."),
  });

  const valid = Number(amount) > 0 && date && (description.trim() || personId);
  const field =
    "w-full rounded-lg border border-gray-300 bg-white px-3 py-2 text-gray-900 placeholder:text-gray-400";

  return (
    <div
      className="fixed inset-0 z-50 flex items-end justify-center bg-black/40 p-0 sm:items-center sm:p-4"
      onClick={() => !save.isPending && onClose()}
    >
      <div
        className="max-h-[92vh] w-full overflow-y-auto rounded-t-2xl bg-white p-5 shadow-xl sm:max-w-md sm:rounded-xl"
        onClick={(e) => e.stopPropagation()}
      >
        <h3 className="text-lg font-bold text-gray-900">Add a payment</h3>
        <p className="mb-4 text-sm text-gray-500">
          For money that isn&apos;t in any statement — cash rent, a cash repayment.
        </p>

        <div className="mb-3 grid grid-cols-2 gap-2">
          {(["out", "in"] as const).map((d) => (
            <button
              key={d}
              type="button"
              onClick={() => setDirection(d)}
              className={`rounded-lg border px-3 py-2 text-sm font-medium ${
                direction === d
                  ? "border-blue-600 bg-blue-50 text-blue-700"
                  : "border-gray-300 bg-white text-gray-700"
              }`}
            >
              {d === "out" ? "I paid" : "I received"}
            </button>
          ))}
        </div>

        <div className="mb-3 grid grid-cols-2 gap-2">
          <label className="text-sm text-gray-700">
            Amount (₹)
            <input
              inputMode="decimal"
              value={amount}
              onChange={(e) => setAmount(e.target.value.replace(/[^\d.]/g, ""))}
              placeholder="10500"
              className={`mt-1 ${field}`}
            />
          </label>
          <label className="text-sm text-gray-700">
            Date
            <input
              type="date"
              value={date}
              max={today}
              onChange={(e) => setDate(e.target.value)}
              className={`mt-1 ${field}`}
            />
          </label>
        </div>

        <label className="mb-3 block text-sm text-gray-700">
          Person (optional)
          <select
            value={personId}
            onChange={(e) => setPersonId(e.target.value)}
            className={`mt-1 ${field}`}
          >
            <option value="">Not one of my people</option>
            {persons.map((p) => (
              <option key={p.id} value={p.id}>
                {p.name}
                {p.role ? ` — ${p.role.replace(/_/g, " ")}` : ""}
              </option>
            ))}
          </select>
        </label>

        {!personId && (
          <label className="mb-3 block text-sm text-gray-700">
            {direction === "out" ? "Paid to" : "Received from"}
            <input
              value={description}
              onChange={(e) => setDescription(e.target.value)}
              placeholder="e.g. Milkman, Electricity (cash)"
              className={`mt-1 ${field}`}
            />
          </label>
        )}

        <label className="mb-3 block text-sm text-gray-700">
          Category (optional)
          <select
            value={categoryId}
            onChange={(e) => setCategoryId(e.target.value)}
            className={`mt-1 ${field}`}
          >
            <option value="">Leave uncategorised</option>
            {[...categories]
              .sort((a, b) => a.name.localeCompare(b.name))
              .map((c) => (
                <option key={c.id} value={c.id}>
                  {c.name}
                </option>
              ))}
          </select>
        </label>

        <label className="mb-4 block text-sm text-gray-700">
          Note (optional)
          <input
            value={note}
            onChange={(e) => setNote(e.target.value)}
            placeholder="e.g. Pravesh's half of May rent"
            className={`mt-1 ${field}`}
          />
        </label>

        {error && <p className="mb-3 text-sm text-red-600">{error}</p>}
        <div className="flex justify-end gap-2">
          <button
            onClick={onClose}
            disabled={save.isPending}
            className="rounded-lg px-4 py-2 text-gray-700 hover:bg-gray-100 disabled:opacity-50"
          >
            Cancel
          </button>
          <button
            onClick={() => save.mutate()}
            disabled={!valid || save.isPending}
            className="rounded-lg bg-blue-600 px-4 py-2 font-medium text-white hover:bg-blue-700 disabled:opacity-50"
          >
            {save.isPending ? "Saving…" : "Add"}
          </button>
        </div>
      </div>
    </div>
  );
}
