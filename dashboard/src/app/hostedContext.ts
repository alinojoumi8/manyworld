import { createContext, useContext } from "react";

export type HostedSession = {
  tenant_id: string;
  user_id: string;
  role: string;
  run: {
    run_id: string;
    run_key?: string;
    display_name?: string;
    status?: string;
  };
};

export const HostedSessionContext = createContext<HostedSession | null>(null);

export function useHostedSession(): HostedSession | null {
  return useContext(HostedSessionContext);
}
