"use client";

import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Bell, Check, EyeOff, RefreshCw, X } from "lucide-react";
import apiClient from "@/lib/api";
import { formatDate } from "@/lib/utils";
import type { Alert, AlertsResponse, AlertStatus, CounterpartiesResponse } from "@/types";

// What each detector is, in a few words, shown as a small tag on the card.
const KIND_LABEL: Record<string, string> = {
  large_payment: "Unusually large",
  possible_duplicate: "Paid twice?",
  new_payee: "New payee",
  category_spike: "Spending jump",
  rent_covered: "Rent share",
  missed_commitment: "Missed payment",
  budget_over: "Over budget",
  budget_pace: "Budget pace",
};

/** A rent alert becomes a recorded fact: the flatmate owes the extra. */
function RecordRentSplit({ alert }: { alert: Alert }) {
  const qc = useQueryClient();
  const [personId, setPersonId] = useState("");
  const { data } = useQuery<CounterpartiesResponse>({
    queryKey: ["counterparties"],
    queryFn: async () => (await apiClient.get("/api/counterparties")).data,
  });
  const persons = (data?.data ?? [])
    .filter((c) => c.kind !== "business")
    .sort((a, b) => Number(b.role === "flatmate") - Number(a.role === "flatmate"));
  const save = useMutation({
    mutationFn: async () =>
      (await apiClient.post(`/api/ledger/from-alert/${alert.id}`, { counterparty_id: personId }))
        .data,
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["alerts"] });
      qc.invalidateQueries({ queryKey: ["ledger"] });
    },
  });
  return (
    <div className="mt-3 flex flex-wrap items-center gap-2 rounded-lg bg-gray-50 p-2">
      <span className="text-xs text-gray-700">Record as owed by</span>
      <select
        value={personId}
        onChange={(e) => setPersonId(e.target.value)}
        className="rounded-lg border border-gray-300 bg-white px-2 py-1 text-xs text-gray-900"
        aria-label="Who owes this"
      >
        <option value="">choose…</option>
        {persons.map((p) => (
          <option key={p.id} value={p.id}>
            {p.name}
            {p.role === "flatmate" ? " (flatmate)" : ""}
          </option>
        ))}
      </select>
      <button
        onClick={() => save.mutate()}
        disabled={!personId || save.isPending}
        className="rounded-lg bg-blue-600 px-2.5 py-1 text-xs font-medium text-white hover:bg-blue-700 disabled:opacity-50"
      >
        Record split
      </button>
      {save.isError && (
        <span className="text-xs text-red-600">
          {(save.error as any)?.response?.data?.detail ?? "Couldn't record."}
        </span>
      )}
    </div>
  );
}

function AlertCard({
  alert,
  busy,
  onUpdate,
}: {
  alert: Alert;
  busy: boolean;
  onUpdate: (status: AlertStatus, suppress?: boolean) => void;
}) {
  const urgent = alert.severity >= 60;
  return (
    <li
      className={`rounded-xl border bg-white p-4 ${
        urgent ? "border-amber-300" : "border-gray-200"
      }`}
    >
      <div className="flex flex-wrap items-center gap-2">
        <span
          className={`rounded-full px-2 py-0.5 text-xs font-medium ${
            urgent ? "bg-amber-50 text-amber-800" : "bg-gray-100 text-gray-700"
          }`}
        >
          {KIND_LABEL[alert.detector] ?? alert.detector}
        </span>
        {alert.occurred_on && (
          <span className="text-xs text-gray-500">{formatDate(alert.occurred_on)}</span>
        )}
      </div>
      <p className="mt-2 font-medium text-gray-900">{alert.title}</p>
      <p className="mt-1 text-sm text-gray-700">{alert.body}</p>
      {alert.status === "open" && alert.detector === "rent_covered" && (
        <RecordRentSplit alert={alert} />
      )}
      {alert.status === "open" ? (
        <div className="mt-3 flex flex-wrap gap-2">
          <button
            disabled={busy}
            onClick={() => onUpdate("resolved")}
            className="inline-flex items-center gap-1 rounded-lg bg-blue-600 px-2.5 py-1 text-xs font-medium text-white hover:bg-blue-700 disabled:opacity-50"
          >
            <Check className="h-3.5 w-3.5" /> Sorted
          </button>
          <button
            disabled={busy}
            onClick={() => onUpdate("dismissed")}
            className="inline-flex items-center gap-1 rounded-lg border border-gray-200 px-2.5 py-1 text-xs font-medium text-gray-700 hover:bg-gray-50 disabled:opacity-50"
          >
            <X className="h-3.5 w-3.5" /> Not a problem
          </button>
          {alert.subject_key && (
            <button
              disabled={busy}
              onClick={() => onUpdate("dismissed", true)}
              title="Never raise this kind of alert about this payee or category again"
              className="inline-flex items-center gap-1 rounded-lg border border-gray-200 px-2.5 py-1 text-xs font-medium text-gray-700 hover:bg-gray-50 disabled:opacity-50"
            >
              <EyeOff className="h-3.5 w-3.5" /> This is normal — stop
            </button>
          )}
        </div>
      ) : (
        <p className="mt-3 text-xs text-gray-500">
          {alert.status === "resolved" ? "Marked sorted" : "Dismissed"}
        </p>
      )}
    </li>
  );
}

export default function AlertsPage() {
  const qc = useQueryClient();
  const [showAll, setShowAll] = useState(false);

  const { data, isLoading, error } = useQuery<AlertsResponse>({
    queryKey: ["alerts", showAll],
    queryFn: async () =>
      (await apiClient.get("/api/alerts", { params: { include_hidden: showAll } })).data,
  });

  const scan = useMutation({
    mutationFn: async () => (await apiClient.post("/api/alerts/scan")).data,
    onSuccess: () => qc.invalidateQueries({ queryKey: ["alerts"] }),
  });

  const update = useMutation({
    mutationFn: async (v: { id: string; status: AlertStatus; suppress?: boolean }) =>
      (await apiClient.patch(`/api/alerts/${v.id}`, { status: v.status, suppress: !!v.suppress }))
        .data,
    onSuccess: () => qc.invalidateQueries({ queryKey: ["alerts"] }),
  });

  const alerts = data?.data ?? [];

  return (
    <div className="mx-auto max-w-3xl space-y-6 p-4 sm:p-6">
      <header className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h1 className="flex items-center gap-2 text-2xl font-semibold text-gray-900">
            <Bell className="h-6 w-6 text-gray-700" /> Alerts
          </h1>
          <p className="mt-1 text-sm text-gray-600">
            Only what&apos;s worth your attention. Tally checks after every import; a handful
            at most, and nothing is raised twice.
          </p>
        </div>
        <button
          onClick={() => scan.mutate()}
          disabled={scan.isPending}
          className="inline-flex items-center gap-1.5 rounded-lg border border-gray-200 bg-white px-3 py-1.5 text-sm font-medium text-gray-700 hover:bg-gray-50 disabled:opacity-50"
        >
          <RefreshCw className={`h-4 w-4 ${scan.isPending ? "animate-spin" : ""}`} />
          Check now
        </button>
      </header>

      {scan.data && (
        <p className="rounded-lg bg-gray-50 px-3 py-2 text-sm text-gray-700">
          {scan.data.new === 0
            ? "Nothing new."
            : `${scan.data.new_visible} new alert${scan.data.new_visible === 1 ? "" : "s"} to read` +
              (scan.data.new > scan.data.new_visible
                ? ` (${scan.data.new - scan.data.new_visible} lower-priority kept aside).`
                : ".")}
        </p>
      )}

      {isLoading && <p className="text-sm text-gray-500">Loading…</p>}
      {error && <p className="text-sm text-red-600">Couldn&apos;t load alerts.</p>}

      {!isLoading && !error && alerts.length === 0 && (
        <div className="rounded-xl border border-dashed border-gray-200 bg-white p-8 text-center">
          <p className="font-medium text-gray-900">All clear</p>
          <p className="mt-1 text-sm text-gray-600">Nothing unusual right now.</p>
        </div>
      )}

      <ul className="space-y-3">
        {alerts.map((a) => (
          <AlertCard
            key={a.id}
            alert={a}
            busy={update.isPending}
            onUpdate={(status, suppress) => update.mutate({ id: a.id, status, suppress })}
          />
        ))}
      </ul>

      {(data?.hidden_open ?? 0) > 0 && !showAll && (
        <button
          onClick={() => setShowAll(true)}
          className="text-sm font-medium text-blue-700 hover:underline"
        >
          Show {data!.hidden_open} lower-priority alert{data!.hidden_open === 1 ? "" : "s"}
        </button>
      )}
      {showAll && (
        <button
          onClick={() => setShowAll(false)}
          className="text-sm font-medium text-blue-700 hover:underline"
        >
          Show only the important ones
        </button>
      )}

    </div>
  );
}
