"use client";

import Link from "next/link";
import { Sparkles } from "lucide-react";
import { useAccess } from "@/lib/access";

/** Shown above AI-backed screens when the server says AI is off for this user.
 *  Everything on the page still works — answers just come from Tally's own
 *  calculations instead of a language model. Renders nothing when AI is on. */
export default function ProNotice({ feature }: { feature: string }) {
  const { data } = useAccess();
  if (!data || data.ai.available) return null;

  const upsell = data.ai.reason === "not_entitled";
  return (
    <div className="mb-4 flex items-start gap-3 rounded-xl border border-amber-200 bg-amber-50 p-3 text-sm">
      <Sparkles className="mt-0.5 h-4 w-4 flex-shrink-0 text-amber-600" aria-hidden="true" />
      <div className="min-w-0 text-amber-900">
        <p className="font-medium text-amber-900">
          {upsell ? `AI ${feature} is a Pro feature` : `AI ${feature} is paused`}
        </p>
        <p className="mt-0.5 text-amber-800">
          {data.ai.message} You still get answers computed straight from your data.{" "}
          <Link href="/access" className="font-medium text-amber-900 underline">
            {upsell ? "See plans" : "Details"}
          </Link>
        </p>
      </div>
    </div>
  );
}
