import { useEffect, useRef, useState } from "react";
import { registerEconomicsSource } from "../../api/ciEconomics/sourceClient";
import type { ProviderSource, SourceRegistration } from "../../api/ciEconomics/sourceSchema";
import type { EconomicsResult } from "../../api/ciEconomics/transport";
import type { ControlPlaneSession } from "../../api/controlPlaneIdentity/schema";

/** One submitted registration and its outcome; the owner outlives the discovery view. */
export function useSourceRegistration(session: ControlPlaneSession | undefined) {
  const [command, setCommand] = useState<{
    source: ProviderSource;
    result?: EconomicsResult<SourceRegistration>;
  }>();
  const registration = useRef<AbortController | undefined>(undefined);
  useEffect(() => () => registration.current?.abort(), []);
  function register(source: ProviderSource) {
    if (registration.current || !session?.roles.includes("configure")) return;
    const controller = new AbortController();
    registration.current = controller;
    setCommand({ source });
    const settle = (result: EconomicsResult<SourceRegistration>) => {
      if (controller.signal.aborted) return;
      registration.current = undefined;
      setCommand({ source, result });
    };
    void registerEconomicsSource(source, session.csrfToken, controller.signal).then(settle, () =>
      settle({ kind: "network-failure" }),
    );
  }
  return { command, pending: command !== undefined && command.result === undefined, register };
}
