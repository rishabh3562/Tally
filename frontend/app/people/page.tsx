"use client";

import { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Check, X, RefreshCw, Search, CalendarClock, Users } from "lucide-react";
import apiClient from "@/lib/api";
import { formatINR } from "@/lib/format";
import { formatDate } from "@/lib/utils";
import { useCategories } from "@/hooks/useCategories";
import CategoryPicker from "@/components/common/CategoryPicker";
import BalancesSection from "@/components/ledger/BalancesSection";
import type {
  Counterparty,
  CounterpartiesResponse,
  Obligation,
  ObligationsResponse,
} from "@/types";

// What a role means, in words a person would use. "friend_or_flatmate" is only
// ever a suggestion — confirming asks which one it is.
const ROLE_LABEL: Record<string, string> = {
  landlord: "Landlord",
  flatmate: "Flatmate",
  friend: "Friend",
  family: "Family",
  regular_vendor: "Regular vendor",
  service: "Service (cook, maid, …)",
  employer: "Employer",
  friend_or_flatmate: "Friend or flatmate",
  self: "You (own account)",
};
const CONFIRMABLE_ROLES = [
  "landlord", "flatmate", "friend", "family", "regular_vendor", "service", "employer", "self",
];

function roleLabel(role: string | null) {
  return role ? ROLE_LABEL[role] ?? role : "—";
}

function ObligationRow({
  ob,
  onDecide,
  busy,
}: {
  ob: Obligation;
  onDecide: (status: "confirmed" | "dismissed") => void;
  busy: boolean;
}) {
  const confirmed = ob.status === "confirmed";
  return (
    <li className="flex flex-wrap items-center gap-x-3 gap-y-2 py-3">
      <div className="min-w-0 flex-1">
        <p className="font-medium text-gray-900">
          {ob.label}
          <span className="ml-2 text-sm font-normal text-gray-500">
            {ob.counterparties?.name}
          </span>
        </p>
        <p className="text-xs text-gray-500">{ob.evidence}</p>
      </div>
      <div className="text-right">
        <p className="font-semibold tabular-nums text-gray-900">
          {formatINR(ob.expected_amount)}
          <span className="text-xs font-normal text-gray-500">/mo</span>
        </p>
        {ob.expected_day && (
          <p className="text-xs text-gray-500">around day {ob.expected_day}</p>
        )}
      </div>
      {confirmed ? (
        <span className="inline-flex items-center gap-1 rounded-full bg-green-50 px-2 py-0.5 text-xs font-medium text-green-700">
          <Check className="h-3 w-3" /> Confirmed
        </span>
      ) : (
        <div className="flex gap-1.5">
          <button
            disabled={busy}
            onClick={() => onDecide("confirmed")}
            className="inline-flex items-center gap-1 rounded-lg bg-blue-600 px-2.5 py-1 text-xs font-medium text-white hover:bg-blue-700 disabled:opacity-50"
          >
            <Check className="h-3.5 w-3.5" /> It&apos;s recurring
          </button>
          <button
            disabled={busy}
            onClick={() => onDecide("dismissed")}
            className="inline-flex items-center gap-1 rounded-lg border border-gray-200 px-2.5 py-1 text-xs font-medium text-gray-700 hover:bg-gray-50 disabled:opacity-50"
          >
            <X className="h-3.5 w-3.5" /> No
          </button>
        </div>
      )}
    </li>
  );
}

function SuggestionCard({
  cp,
  onConfirm,
  onDismiss,
  busy,
}: {
  cp: Counterparty;
  onConfirm: (role: string) => void;
  onDismiss: () => void;
  busy: boolean;
}) {
  // An ambiguous suggestion has to be resolved to a real role before confirming.
  const ambiguous = cp.role === "friend_or_flatmate";
  const [choice, setChoice] = useState(ambiguous ? "" : cp.role ?? "");
  return (
    <li className="rounded-xl border border-gray-200 bg-white p-4">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <p className="font-medium text-gray-900">{cp.name}</p>
        <p className="text-sm tabular-nums text-gray-700">
          paid {formatINR(cp.out_total)}
          {cp.in_total > 0 && (
            <span className="text-green-700"> · received {formatINR(cp.in_total)}</span>
          )}
        </p>
      </div>
      <p className="mt-1 text-sm text-gray-700">
        Looks like: <span className="font-medium">{roleLabel(cp.role)}</span>
      </p>
      {cp.role_evidence && (
        <p className="mt-0.5 text-xs text-gray-500">Why: {cp.role_evidence}</p>
      )}
      {cp.role === "landlord" && (
        <p className="mt-0.5 text-xs text-gray-500">
          Confirming files every payment to them under Rent, now and on future imports.
        </p>
      )}
      <div className="mt-3 flex flex-wrap items-center gap-2">
        <select
          value={choice}
          onChange={(e) => setChoice(e.target.value)}
          className="rounded-lg border border-gray-200 bg-white px-2 py-1 text-sm text-gray-900"
          aria-label={`Role for ${cp.name}`}
        >
          <option value="" disabled>
            Choose what they are…
          </option>
          {CONFIRMABLE_ROLES.map((r) => (
            <option key={r} value={r}>
              {ROLE_LABEL[r]}
            </option>
          ))}
        </select>
        <button
          disabled={busy || !choice}
          onClick={() => onConfirm(choice)}
          className="inline-flex items-center gap-1 rounded-lg bg-blue-600 px-3 py-1 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-50"
        >
          <Check className="h-4 w-4" /> Confirm
        </button>
        <button
          disabled={busy}
          onClick={onDismiss}
          className="inline-flex items-center gap-1 rounded-lg border border-gray-200 px-3 py-1 text-sm font-medium text-gray-700 hover:bg-gray-50 disabled:opacity-50"
        >
          <X className="h-4 w-4" /> Not right
        </button>
      </div>
    </li>
  );
}

function EveryoneRow({
  cp,
  onCategory,
  busy,
}: {
  cp: Counterparty;
  onCategory: (categoryId: string) => void;
  busy: boolean;
}) {
  const { categories } = useCategories();
  const [open, setOpen] = useState(false);
  const selectable = useMemo(() => categories.filter((c) => c.name !== "Other"), [categories]);
  return (
    <li className="py-3">
      <button
        onClick={() => setOpen((o) => !o)}
        className="flex w-full flex-wrap items-center gap-x-3 gap-y-1 text-left"
      >
        <span className="min-w-0 flex-1">
          <span className="block truncate font-medium text-gray-900">{cp.name}</span>
          <span className="block text-xs text-gray-500">
            {cp.role_status === "confirmed" ? roleLabel(cp.role) : cp.kind === "business" ? "Business" : "Not sure yet"}
            {" · "}
            {cp.default_category ?? cp.top_category ?? "Other"}
            {cp.last_seen && ` · last ${formatDate(cp.last_seen)}`}
            {cp.aliases.length > 1 && ` · ${cp.aliases.length} spellings`}
          </span>
        </span>
        <span className="text-right text-sm tabular-nums text-gray-900">
          {formatINR(cp.out_total)}
          {cp.in_total > 0 && (
            <span className="block text-xs text-green-700">+{formatINR(cp.in_total)} in</span>
          )}
        </span>
      </button>
      {open && (
        <div className="mt-2 space-y-2 rounded-lg bg-gray-50 p-3">
          {cp.aliases.length > 1 && (
            <p className="text-xs text-gray-600">
              Appears as: {cp.aliases.join(", ")}
            </p>
          )}
          <p className="text-xs text-gray-600">
            File everything paid to {cp.name} under:
          </p>
          <CategoryPicker
            categories={selectable}
            onSelect={onCategory}
            disabled={busy}
            placeholder="Search a category…"
          />
        </div>
      )}
    </li>
  );
}

export default function PeoplePage() {
  const queryClient = useQueryClient();
  const [query, setQuery] = useState("");

  const cps = useQuery({
    queryKey: ["counterparties"],
    queryFn: async () =>
      (await apiClient.get("/api/counterparties")).data as CounterpartiesResponse,
  });
  const obs = useQuery({
    queryKey: ["obligations"],
    queryFn: async () =>
      (await apiClient.get("/api/counterparties/obligations")).data as ObligationsResponse,
  });

  const refresh = () => {
    queryClient.invalidateQueries({ queryKey: ["counterparties"] });
    queryClient.invalidateQueries({ queryKey: ["obligations"] });
    queryClient.invalidateQueries({ queryKey: ["transactions"] });
    queryClient.invalidateQueries({ queryKey: ["triage"] });
  };

  const sync = useMutation({
    mutationFn: async () => (await apiClient.post("/api/counterparties/sync")).data,
    onSuccess: refresh,
  });
  const decide = useMutation({
    mutationFn: async ({ id, body }: { id: string; body: Record<string, unknown> }) =>
      (await apiClient.patch(`/api/counterparties/${id}`, body)).data,
    onSuccess: refresh,
  });
  const decideOb = useMutation({
    mutationFn: async ({ id, status }: { id: string; status: string }) =>
      (await apiClient.patch(`/api/counterparties/obligations/${id}`, { status })).data,
    onSuccess: refresh,
  });

  const all = useMemo(() => cps.data?.data ?? [], [cps.data]);
  const toReview = all.filter((c) => c.role_status === "suggested");
  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return all;
    return all.filter(
      (c) => c.name.toLowerCase().includes(q) || c.aliases.some((a) => a.toLowerCase().includes(q))
    );
  }, [all, query]);
  const obligations = obs.data?.data ?? [];
  const busy = decide.isPending || decideOb.isPending || sync.isPending;

  return (
    <div className="mx-auto max-w-3xl space-y-8 px-4 py-6">
      <header className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h1 className="flex items-center gap-2 text-2xl font-semibold text-gray-900">
            <Users className="h-6 w-6" /> People &amp; places
          </h1>
          <p className="mt-1 text-sm text-gray-600">
            Who your money goes to. Tally suggests what each one is from how you pay
            them — nothing is decided until you confirm it.
          </p>
        </div>
        <button
          onClick={() => sync.mutate()}
          disabled={busy}
          className="inline-flex items-center gap-1.5 rounded-lg border border-gray-200 bg-white px-3 py-1.5 text-sm font-medium text-gray-700 hover:bg-gray-50 disabled:opacity-50"
        >
          <RefreshCw className={`h-4 w-4 ${sync.isPending ? "animate-spin" : ""}`} />
          Rescan
        </button>
      </header>

      {(cps.error || obs.error) && (
        <p className="rounded-lg bg-red-50 px-3 py-2 text-sm text-red-700">
          Couldn&apos;t load this page. If you just updated Tally, the database may need
          migration 007.
        </p>
      )}

      {cps.data && all.length === 0 && (
        <div className="rounded-xl border border-dashed border-gray-300 p-6 text-center">
          <p className="text-sm text-gray-700">No one mapped yet.</p>
          <button
            onClick={() => sync.mutate()}
            disabled={busy}
            className="mt-3 rounded-lg bg-blue-600 px-3 py-1.5 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-50"
          >
            Scan my transactions
          </button>
        </div>
      )}

      {cps.data && all.length > 0 && <BalancesSection people={all} />}

      {obligations.length > 0 && (
        <section>
          <h2 className="flex items-center gap-2 text-lg font-semibold text-gray-900">
            <CalendarClock className="h-5 w-5" /> Monthly commitments
          </h2>
          {(obs.data?.confirmed_monthly_total ?? 0) > 0 && (
            <p className="text-sm text-gray-600">
              Confirmed: {formatINR(obs.data!.confirmed_monthly_total)} every month
            </p>
          )}
          <ul className="mt-2 divide-y divide-gray-100 rounded-xl border border-gray-200 bg-white px-4">
            {obligations.map((ob) => (
              <ObligationRow
                key={ob.id}
                ob={ob}
                busy={busy}
                onDecide={(status) => decideOb.mutate({ id: ob.id, status })}
              />
            ))}
          </ul>
        </section>
      )}

      {toReview.length > 0 && (
        <section>
          <h2 className="text-lg font-semibold text-gray-900">
            Is this right? <span className="text-sm font-normal text-gray-500">({toReview.length})</span>
          </h2>
          <ul className="mt-2 space-y-3">
            {toReview.map((cp) => (
              <SuggestionCard
                key={cp.id}
                cp={cp}
                busy={busy}
                onConfirm={(role) =>
                  decide.mutate({ id: cp.id, body: { role, role_status: "confirmed" } })
                }
                onDismiss={() => decide.mutate({ id: cp.id, body: { role_status: "dismissed" } })}
              />
            ))}
          </ul>
        </section>
      )}

      {all.length > 0 && (
        <section>
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h2 className="text-lg font-semibold text-gray-900">
              Everyone <span className="text-sm font-normal text-gray-500">({all.length})</span>
            </h2>
            <label className="relative">
              <Search className="pointer-events-none absolute left-2.5 top-2 h-4 w-4 text-gray-400" />
              <input
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                placeholder="Find a name…"
                className="w-48 rounded-lg border border-gray-200 bg-white py-1.5 pl-8 pr-2 text-sm text-gray-900 placeholder:text-gray-400"
              />
            </label>
          </div>
          <ul className="mt-2 divide-y divide-gray-100 rounded-xl border border-gray-200 bg-white px-4">
            {filtered.slice(0, 200).map((cp) => (
              <EveryoneRow
                key={cp.id}
                cp={cp}
                busy={busy}
                onCategory={(categoryId) =>
                  decide.mutate({ id: cp.id, body: { default_category_id: categoryId } })
                }
              />
            ))}
          </ul>
        </section>
      )}
    </div>
  );
}
