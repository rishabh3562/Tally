"use client";

import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { KeyRound, Trash2, Unlock, X } from "lucide-react";
import apiClient from "@/lib/api";

type Masked = {
  name: string;
  dob_set: boolean;
  mobile: string;
  pan: string;
  customer_ids: string[];
  account_numbers: string[];
  card_last4: string[];
  formats: string[];
  remembered_passwords: number;
  learned: Record<string, number>;
};

type View = {
  enabled: boolean;
  reason: string | null;
  profile: Masked;
  placeholders: Record<string, string>;
  common_formats: string[];
};

const INPUT =
  "w-full rounded-lg border border-gray-300 bg-white px-3 py-2 text-sm text-gray-900 placeholder:text-gray-400";

const list = (s: string) =>
  s
    .split(/[,\n]/)
    .map((x) => x.trim())
    .filter(Boolean);

function Field({
  label,
  saved,
  children,
}: {
  label: string;
  saved?: string;
  children: React.ReactNode;
}) {
  return (
    <label className="block">
      <span className="flex items-baseline justify-between text-sm font-medium text-gray-700">
        {label}
        {saved && <span className="text-xs font-normal text-green-700">saved: {saved}</span>}
      </span>
      <div className="mt-1">{children}</div>
    </label>
  );
}

export default function PdfPasswordsPage() {
  const qc = useQueryClient();
  const { data, isLoading } = useQuery<View>({
    queryKey: ["pdf-unlock"],
    queryFn: async () => (await apiClient.get("/api/pdf-unlock")).data,
  });

  const [name, setName] = useState("");
  const [dob, setDob] = useState("");
  const [mobile, setMobile] = useState("");
  const [pan, setPan] = useState("");
  const [custIds, setCustIds] = useState("");
  const [accounts, setAccounts] = useState("");
  const [cards, setCards] = useState("");
  const [newFormat, setNewFormat] = useState("");
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null);

  const put = useMutation({
    mutationFn: async (body: Record<string, unknown>) =>
      (await apiClient.put("/api/pdf-unlock", body)).data as View,
    onSuccess: (v) => {
      qc.setQueryData(["pdf-unlock"], v);
      setMsg({ ok: true, text: "Saved." });
    },
    onError: (e: any) => setMsg({ ok: false, text: e.response?.data?.detail || "Couldn't save." }),
  });
  const forget = useMutation({
    mutationFn: async () => (await apiClient.delete("/api/pdf-unlock")).data as View,
    onSuccess: (v) => {
      qc.setQueryData(["pdf-unlock"], v);
      setMsg({ ok: true, text: "Everything saved here is gone." });
    },
  });

  const saveDetails = () => {
    const body: Record<string, unknown> = {};
    if (name.trim()) body.full_name = name;
    if (dob) body.dob = dob;
    if (mobile.trim()) body.mobile = mobile;
    if (pan.trim()) body.pan = pan;
    if (custIds.trim()) body.customer_ids = list(custIds);
    if (accounts.trim()) body.account_numbers = list(accounts);
    if (cards.trim()) body.card_last4 = list(cards);
    if (!Object.keys(body).length) {
      setMsg({ ok: false, text: "Type at least one detail to save." });
      return;
    }
    put.mutate(body, {
      onSuccess: () => {
        setName("");
        setDob("");
        setMobile("");
        setPan("");
        setCustIds("");
        setAccounts("");
        setCards("");
      },
    });
  };

  // ---- unlock a PDF (download the copy without a password)
  const [file, setFile] = useState<File | null>(null);
  const [pw, setPw] = useState("");
  const [remember, setRemember] = useState(false);
  const [unlockMsg, setUnlockMsg] = useState<{ ok: boolean; text: string } | null>(null);
  const [unlocking, setUnlocking] = useState(false);

  const unlock = async () => {
    if (!file) return;
    setUnlocking(true);
    setUnlockMsg(null);
    const fd = new FormData();
    fd.append("file", file);
    if (pw) fd.append("password", pw);
    if (remember && pw) fd.append("remember", "true");
    try {
      const res = await apiClient.post("/api/pdf-unlock/unlock", fd, {
        responseType: "blob",
        headers: { "Content-Type": "multipart/form-data" },
      });
      const url = URL.createObjectURL(res.data as Blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = file.name.replace(/\.pdf$/i, "") + "-unlocked.pdf";
      a.click();
      URL.revokeObjectURL(url);
      const how = res.headers["x-unlocked-with"];
      setUnlockMsg({
        ok: true,
        text: `Unlocked${how ? ` (${how === "typed" ? "with the password you typed" : how})` : ""} — the downloaded copy opens without a password.`,
      });
      setPw("");
      qc.invalidateQueries({ queryKey: ["pdf-unlock"] });
    } catch (e: any) {
      let text = "Couldn't unlock it.";
      try {
        const body = JSON.parse(await (e.response?.data as Blob).text());
        text = body.detail?.message || body.detail || text;
      } catch {
        /* keep the generic message */
      }
      setUnlockMsg({ ok: false, text });
    } finally {
      setUnlocking(false);
    }
  };

  const p = data?.profile;
  const disabled = data && !data.enabled;

  return (
    <div className="mx-auto max-w-3xl space-y-6 p-4 sm:p-6">
      <header>
        <h1 className="flex items-center gap-2 text-2xl font-semibold text-gray-900">
          <KeyRound className="h-6 w-6 text-gray-700" /> PDF passwords
        </h1>
        <p className="mt-1 text-sm text-gray-600">
          Bank statements are locked with a password made from your details — usually something
          like the first letters of your name and your date of birth. Save the details once and
          Tally tries the common formats on every locked PDF you upload, so you never type a
          password again. The format that works is remembered and tried first next time.
        </p>
      </header>

      {isLoading && <p className="text-sm text-gray-500">Loading…</p>}
      {disabled && (
        <p className="rounded-lg bg-amber-50 px-3 py-2 text-sm text-amber-800">{data?.reason}</p>
      )}
      {msg && (
        <p
          className={`rounded-lg px-3 py-2 text-sm ${msg.ok ? "bg-green-50 text-green-800" : "bg-red-50 text-red-700"}`}
        >
          {msg.text}
        </p>
      )}

      <section className="rounded-xl border border-gray-200 bg-white p-4">
        <h2 className="font-semibold text-gray-900">Your details</h2>
        <p className="mt-1 text-xs text-gray-500">
          Stored encrypted and never shown back in full. Fill only what you want to change.
        </p>
        <div className="mt-3 grid gap-3 sm:grid-cols-2">
          <Field label="Full name (as the bank has it)" saved={p?.name}>
            <input autoComplete="off" value={name} onChange={(e) => setName(e.target.value)} className={INPUT} />
          </Field>
          <Field label="Date of birth" saved={p?.dob_set ? "yes" : undefined}>
            <input type="date" value={dob} onChange={(e) => setDob(e.target.value)} className={INPUT} />
          </Field>
          <Field label="Registered mobile" saved={p?.mobile}>
            <input autoComplete="off" inputMode="tel" value={mobile} onChange={(e) => setMobile(e.target.value)} className={INPUT} />
          </Field>
          <Field label="PAN" saved={p?.pan}>
            <input autoComplete="off" value={pan} onChange={(e) => setPan(e.target.value)} className={INPUT} />
          </Field>
          <Field label="Customer IDs / CRNs (comma-separated)" saved={p?.customer_ids.join(", ")}>
            <input autoComplete="off" value={custIds} onChange={(e) => setCustIds(e.target.value)} className={INPUT} />
          </Field>
          <Field label="Account numbers (comma-separated)" saved={p?.account_numbers.join(", ")}>
            <input autoComplete="off" inputMode="numeric" value={accounts} onChange={(e) => setAccounts(e.target.value)} className={INPUT} />
          </Field>
          <Field label="Card last 4 digits (comma-separated)" saved={p?.card_last4.join(", ")}>
            <input autoComplete="off" inputMode="numeric" value={cards} onChange={(e) => setCards(e.target.value)} className={INPUT} />
          </Field>
        </div>
        <div className="mt-4 flex flex-wrap gap-2">
          <button
            onClick={saveDetails}
            disabled={put.isPending || !!disabled}
            className="rounded-lg bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-50"
          >
            Save details
          </button>
          <button
            onClick={() => {
              if (confirm("Forget every saved detail, format and remembered password?")) forget.mutate();
            }}
            className="flex items-center gap-1 rounded-lg border border-gray-300 bg-white px-3 py-2 text-sm text-red-700 hover:bg-red-50"
          >
            <Trash2 className="h-4 w-4" /> Forget everything
          </button>
        </div>
      </section>

      <section className="rounded-xl border border-gray-200 bg-white p-4">
        <h2 className="font-semibold text-gray-900">Password formats</h2>
        <p className="mt-1 text-sm text-gray-600">
          Tally already tries {data?.common_formats.length ?? "dozens of"} common formats. The
          email your bank sends with the statement says the exact one — add it here if it isn&apos;t
          covered, using these pieces:
        </p>
        <div className="mt-2 flex flex-wrap gap-1.5">
          {Object.entries(data?.placeholders ?? {}).map(([k, v]) => (
            <button
              key={k}
              title={v}
              onClick={() => setNewFormat((f) => f + `{${k}}`)}
              className="rounded border border-gray-200 bg-gray-50 px-1.5 py-0.5 font-mono text-xs text-gray-700 hover:bg-gray-100"
            >
              {`{${k}}`}
            </button>
          ))}
        </div>
        <div className="mt-3 flex gap-2">
          <input
            autoComplete="off"
            value={newFormat}
            onChange={(e) => setNewFormat(e.target.value)}
            placeholder="e.g. {NAME4}{DDMM}"
            className={`${INPUT} font-mono`}
          />
          <button
            onClick={() =>
              put.mutate(
                { formats: [...(p?.formats ?? []), newFormat.trim()] },
                { onSuccess: () => setNewFormat("") },
              )
            }
            disabled={!newFormat.trim() || put.isPending || !!disabled}
            className="rounded-lg bg-blue-600 px-3 py-2 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-50"
          >
            Add
          </button>
        </div>
        {p && p.formats.length > 0 && (
          <ul className="mt-3 flex flex-wrap gap-2">
            {p.formats.map((f) => (
              <li key={f} className="flex items-center gap-1 rounded-full bg-blue-50 px-2.5 py-1 font-mono text-xs text-blue-800">
                {f}
                <button
                  aria-label={`Remove ${f}`}
                  onClick={() => put.mutate({ formats: p.formats.filter((x) => x !== f) })}
                  className="text-blue-600 hover:text-red-600"
                >
                  <X className="h-3 w-3" />
                </button>
              </li>
            ))}
          </ul>
        )}
        <div className="mt-3 space-y-1 text-sm text-gray-700">
          {p && Object.keys(p.learned).length > 0 && (
            <p>
              Worked before:{" "}
              {Object.entries(p.learned).map(([f, n]) => (
                <span key={f} className="mr-2 font-mono text-xs text-gray-800">
                  {f} ×{n}
                </span>
              ))}
            </p>
          )}
          {p && p.remembered_passwords > 0 && (
            <p className="flex items-center gap-2">
              {p.remembered_passwords} remembered password{p.remembered_passwords > 1 ? "s" : ""}
              <button
                onClick={() => put.mutate({ passwords: [] })}
                className="text-xs text-red-700 hover:underline"
              >
                forget them
              </button>
            </p>
          )}
        </div>
      </section>

      <section className="rounded-xl border border-gray-200 bg-white p-4">
        <h2 className="flex items-center gap-2 font-semibold text-gray-900">
          <Unlock className="h-4 w-4 text-gray-700" /> Unlock a PDF
        </h2>
        <p className="mt-1 text-sm text-gray-600">
          Get a copy of a statement that opens without a password. (Uploading a locked PDF on the
          Upload page does this by itself.)
        </p>
        {unlockMsg && (
          <p
            className={`mt-2 rounded-lg px-3 py-2 text-sm ${unlockMsg.ok ? "bg-green-50 text-green-800" : "bg-red-50 text-red-700"}`}
          >
            {unlockMsg.text}
          </p>
        )}
        <div className="mt-3 space-y-2">
          <input
            type="file"
            accept=".pdf"
            onChange={(e) => setFile(e.target.files?.[0] ?? null)}
            className="block w-full text-sm text-gray-700 file:mr-3 file:rounded-lg file:border-0 file:bg-gray-100 file:px-3 file:py-1.5 file:text-gray-800"
          />
          <input
            type="password"
            autoComplete="off"
            value={pw}
            onChange={(e) => setPw(e.target.value)}
            placeholder="Password (optional — saved details are tried first)"
            className={INPUT}
          />
          <label className="flex items-center gap-2 text-sm text-gray-700">
            <input type="checkbox" checked={remember} onChange={(e) => setRemember(e.target.checked)} />
            Remember this password (encrypted) for next time
          </label>
          <button
            onClick={unlock}
            disabled={!file || unlocking}
            className="rounded-lg bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-50"
          >
            {unlocking ? "Unlocking…" : "Unlock and download"}
          </button>
        </div>
      </section>
    </div>
  );
}
