import { useQuery } from "@tanstack/react-query";
import apiClient from "@/lib/api";

/** What the backend's RBAC says about the signed-in user (GET /api/access/me).
 *  The server is the authority — this only decides what to SHOW; every
 *  privileged endpoint re-checks on its own. */
export type Role = "free" | "pro" | "admin" | "owner";

export type AIStatus = {
  available: boolean;
  reason: "ok" | "not_entitled" | "no_provider" | "daily_limit" | string;
  message: string;
  used_today: number;
  daily_limit: number | null;
};

export type MyAccess = {
  role: Role;
  source: "env" | "db" | "default";
  expires_at: string | null;
  capabilities: string[];
  grantable_roles: Role[];
  ai: AIStatus;
};

export const CAP = {
  AI_USE: "ai.use",
  AI_MODELS_MANAGE: "ai.models.manage",
  ROLES_VIEW: "roles.view",
  ROLES_GRANT: "roles.grant",
} as const;

export function useAccess() {
  return useQuery<MyAccess>({
    queryKey: ["access", "me"],
    queryFn: async () => (await apiClient.get("/api/access/me")).data,
    staleTime: 60_000,
  });
}

export function can(access: MyAccess | undefined, capability: string): boolean {
  return Boolean(access?.capabilities.includes(capability));
}

export const ROLE_LABEL: Record<Role, string> = {
  free: "Free",
  pro: "Pro",
  admin: "Admin",
  owner: "Owner",
};
