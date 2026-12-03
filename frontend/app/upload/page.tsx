"use client";

import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import Link from "next/link";
import apiClient from "@/lib/api";
import { Upload, CheckCircle, AlertCircle } from "lucide-react";

export default function UploadPage() {
  const [selectedFile, setSelectedFile] = useState<File | null>(null);
  const [accountId, setAccountId] = useState("");
  const [bankCode, setBankCode] = useState("AUTO");
  const [jobId, setJobId] = useState("");
  const [uploading, setUploading] = useState(false);
  const [error, setError] = useState("");
  // A locked PDF fails with `password_required`; keep the file so the user can
  // unlock it without picking it again. The password is sent once, never kept.
  const [lastFile, setLastFile] = useState<File | null>(null);
  const [password, setPassword] = useState("");
  const [rememberPw, setRememberPw] = useState(false);

  const { data: accounts } = useQuery({
    queryKey: ["accounts"],
    queryFn: async () => {
      const response = await apiClient.get("/api/accounts");
      return response.data;
    },
  });

  const { data: jobStatus } = useQuery({
    queryKey: ["job", jobId],
    queryFn: async () => {
      if (!jobId) return null;
      const response = await apiClient.get(`/api/jobs/${jobId}`);
      return response.data;
    },
    enabled: !!jobId,
    // Poll every 2s while the job is still running, then STOP once it reaches a
    // terminal state — otherwise it hammers /api/jobs/{id} forever.
    refetchInterval: (query) => {
      const status = query.state.data?.status;
      if (status === "done" || status === "failed") return false;
      return 2000;
    },
  });

  const handleFileChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (file) {
      setSelectedFile(file);
      setError("");
    }
  };

  const send = async (file: File, pdfPassword?: string) => {
    setUploading(true);
    setError("");

    const formData = new FormData();
    formData.append("file", file);
    formData.append("account_id", accountId);
    formData.append("bank_code", bankCode);
    if (pdfPassword) formData.append("password", pdfPassword);
    if (pdfPassword && rememberPw) formData.append("remember_password", "true");
    setLastFile(file);
    setPassword("");

    try {
      const response = await apiClient.post("/api/upload-statement", formData, {
        headers: {
          "Content-Type": "multipart/form-data",
        },
      });

      setJobId(response.data.job_id);
      setSelectedFile(null);
    } catch (err: any) {
      setError(err.response?.data?.detail || "Upload failed");
    } finally {
      setUploading(false);
    }
  };

  const handleUpload = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!selectedFile || !accountId) {
      setError("Please select a file and account");
      return;
    }
    await send(selectedFile);
  };

  const needsPassword =
    jobStatus?.status === "failed" &&
    (jobStatus?.error === "password_required" || jobStatus?.error === "wrong_password");

  return (
    <div className="max-w-2xl mx-auto">
      <h1 className="text-2xl font-bold text-gray-900 md:text-4xl mb-8">Upload Bank Statement</h1>

      {!jobId ? (
        <form onSubmit={handleUpload} className="bg-white rounded-lg shadow p-8">
          {error && (
            <div className="bg-red-50 border border-red-200 text-red-700 px-4 py-3 rounded mb-6">
              {error}
            </div>
          )}

          <div className="mb-6">
            <label className="block text-sm font-medium text-gray-700 mb-2">
              Select Account
            </label>
            <select
              value={accountId}
              onChange={(e) => setAccountId(e.target.value)}
              className="w-full px-4 py-2 border border-gray-300 rounded-lg text-gray-900 bg-white focus:ring-2 focus:ring-blue-500"
            >
              <option value="">Choose an account...</option>
              {accounts?.map((acc: any) => (
                <option key={acc.id} value={acc.id}>
                  {acc.name} ({acc.type})
                </option>
              ))}
            </select>
          </div>

          <div className="mb-6">
            <label className="block text-sm font-medium text-gray-700 mb-2">
              Bank
            </label>
            <p className="mb-2 text-xs text-gray-500">
              Tally reads the columns from the file itself, so any bank works and Google Pay
              is recognised automatically. Upload in any order: a payment that appears in
              both Google Pay and your bank statement becomes one transaction with the
              best of both.
            </p>
            <select
              value={bankCode}
              onChange={(e) => setBankCode(e.target.value)}
              className="w-full px-4 py-2 border border-gray-300 rounded-lg text-gray-900 bg-white focus:ring-2 focus:ring-blue-500"
            >
              <option value="AUTO">Detect automatically</option>
              <option value="HDFC">HDFC Bank</option>
              <option value="ICICI">ICICI Bank</option>
              <option value="SBI">SBI</option>
              <option value="AXIS">Axis Bank</option>
              <option value="KOTAK">Kotak Bank</option>
              <option value="IDFC">IDFC Bank</option>
            </select>
          </div>

          <div className="mb-6">
            <label className="block text-sm font-medium text-gray-700 mb-4">
              Select File (PDF, CSV, Excel — any bank or UPI app)
            </label>
            <div className="border-2 border-dashed border-gray-300 rounded-lg p-8 text-center hover:border-blue-500 transition cursor-pointer">
              <input
                type="file"
                onChange={handleFileChange}
                accept=".pdf,.csv,.xlsx,.xls,.txt"
                className="hidden"
                id="file-input"
              />
              <label htmlFor="file-input" className="cursor-pointer">
                <Upload className="mx-auto w-12 h-12 text-gray-400 mb-2" />
                {selectedFile ? (
                  <>
                    <p className="font-medium text-gray-900">{selectedFile.name}</p>
                    <p className="text-sm text-gray-500">
                      {(selectedFile.size / 1024 / 1024).toFixed(2)} MB
                    </p>
                  </>
                ) : (
                  <>
                    <p className="font-medium text-gray-900">Click to select file</p>
                    <p className="text-sm text-gray-500">or drag and drop</p>
                  </>
                )}
              </label>
            </div>
          </div>

          <button
            type="submit"
            disabled={uploading}
            className="w-full bg-blue-600 hover:bg-blue-700 disabled:bg-gray-400 text-white font-medium py-2 px-4 rounded-lg transition"
          >
            {uploading ? "Uploading..." : "Upload Statement"}
          </button>
        </form>
      ) : (
        <div className="bg-white rounded-lg shadow p-8">
          <div className="text-center">
            {jobStatus?.status === "done" && (
              <>
                <CheckCircle className="mx-auto w-16 h-16 text-green-500 mb-4" />
                <h2 className="text-2xl font-bold text-gray-900 mb-2">Upload Complete!</h2>
                <p className="text-gray-600 mb-6">
                  {jobStatus?.message || "Your transactions have been imported."}
                </p>
                {jobStatus?.stats?.unlocked_with && (
                  <p className="-mt-4 mb-6 text-sm text-gray-500">
                    The PDF was locked — opened with {jobStatus.stats.unlocked_with}.
                  </p>
                )}
              </>
            )}
            {(!jobStatus || jobStatus?.status === "queued" || jobStatus?.status === "processing") && (
              <>
                <div className="mx-auto w-16 h-16 border-4 border-blue-500 border-t-transparent rounded-full animate-spin mb-4"></div>
                <h2 className="text-2xl font-bold text-gray-900 mb-2">Processing...</h2>
                <p className="text-gray-600">Parsing, deduplicating and categorizing your transactions...</p>
              </>
            )}
            {jobStatus?.status === "failed" && (
              <>
                <AlertCircle className="mx-auto w-16 h-16 text-red-500 mb-4" />
                <h2 className="text-2xl font-bold text-gray-900 mb-2">Upload Failed</h2>
                <p className="text-gray-600 mb-2">
                  {jobStatus?.message || jobStatus?.error || "Unknown error"}
                </p>
                {needsPassword && lastFile && (
                  <form
                    onSubmit={(e) => {
                      e.preventDefault();
                      if (password) send(lastFile, password);
                    }}
                    className="mx-auto mt-4 flex max-w-sm gap-2"
                  >
                    <input
                      type="password"
                      autoFocus
                      autoComplete="off"
                      value={password}
                      onChange={(e) => setPassword(e.target.value)}
                      placeholder="PDF password"
                      aria-label="PDF password"
                      className="min-w-0 flex-1 rounded-lg border border-gray-300 bg-white px-3 py-2 text-gray-900 placeholder:text-gray-400"
                    />
                    <button
                      type="submit"
                      disabled={!password || uploading}
                      className="rounded-lg bg-blue-600 px-4 py-2 font-medium text-white hover:bg-blue-700 disabled:bg-gray-400"
                    >
                      {uploading ? "Unlocking…" : "Unlock"}
                    </button>
                  </form>
                )}
                {needsPassword && (
                  <div className="mx-auto mt-2 max-w-sm space-y-1 text-left text-sm text-gray-600">
                    <label className="flex items-center gap-2 text-gray-700">
                      <input
                        type="checkbox"
                        checked={rememberPw}
                        onChange={(e) => setRememberPw(e.target.checked)}
                      />
                      Remember this password (encrypted)
                    </label>
                    <p>
                      Or{" "}
                      <Link href="/pdf-passwords" className="text-blue-700 hover:underline">
                        save your details once
                      </Link>{" "}
                      and locked statements open by themselves.
                    </p>
                  </div>
                )}
              </>
            )}
          </div>

          {/* Metrics breakdown, once the backend has recorded them */}
          {jobStatus?.stats && (
            <div className="mt-6 border-t pt-6 text-left">
              <div className="grid grid-cols-2 sm:grid-cols-4 gap-3 mb-4">
                {[
                  { label: "Parsed", value: jobStatus.stats.parsed },
                  { label: "Imported", value: jobStatus.stats.inserted },
                  { label: "Duplicates", value: jobStatus.stats.duplicates_skipped },
                  { label: "Failed", value: jobStatus.stats.failed },
                ].map((m) => (
                  <div key={m.label} className="bg-gray-50 rounded-lg p-3 text-center">
                    <p className="text-2xl font-bold text-gray-900">{m.value ?? 0}</p>
                    <p className="text-xs text-gray-500 uppercase tracking-wide">{m.label}</p>
                  </div>
                ))}
              </div>

              {(jobStatus.stats.debit_count > 0 || jobStatus.stats.credit_count > 0) && (
                <div className="flex gap-4 text-sm text-gray-600 mb-4">
                  <span>💸 Paid: ₹{Number(jobStatus.stats.debit_total || 0).toLocaleString("en-IN", { maximumFractionDigits: 0 })} ({jobStatus.stats.debit_count})</span>
                  <span>💰 Received: ₹{Number(jobStatus.stats.credit_total || 0).toLocaleString("en-IN", { maximumFractionDigits: 0 })} ({jobStatus.stats.credit_count})</span>
                </div>
              )}

              {jobStatus.stats.categories && Object.keys(jobStatus.stats.categories).length > 0 && (
                <div className="flex flex-wrap gap-2 mb-2">
                  {Object.entries(jobStatus.stats.categories).map(([name, count]) => (
                    <span key={name} className="bg-blue-50 text-blue-700 text-xs px-2 py-1 rounded-full">
                      {name}: {count as number}
                    </span>
                  ))}
                </div>
              )}

              {Array.isArray(jobStatus.stats.errors) && jobStatus.stats.errors.length > 0 && (
                <details className="mt-3 text-sm">
                  <summary className="cursor-pointer text-red-600">
                    {jobStatus.stats.errors.length} row error(s)
                  </summary>
                  <ul className="mt-2 list-disc list-inside text-gray-500 space-y-1">
                    {jobStatus.stats.errors.map((err: string, i: number) => (
                      <li key={i}>{err}</li>
                    ))}
                  </ul>
                </details>
              )}
            </div>
          )}

          <div className="mt-8 text-center">
            <button
              onClick={() => {
                setJobId("");
                setSelectedFile(null);
                setLastFile(null);
                setPassword("");
              }}
              className="bg-blue-600 hover:bg-blue-700 text-white font-medium py-2 px-6 rounded-lg transition"
            >
              Upload Another File
            </button>
          </div>
        </div>
      )}
    </div>
  );
}
