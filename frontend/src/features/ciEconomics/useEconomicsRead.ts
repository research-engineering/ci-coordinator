import { useEffect, useRef, useState } from "react";
import type { EconomicsResult } from "../../api/ciEconomics/transport";

interface Settled<T> {
  readonly read: (signal: AbortSignal) => Promise<EconomicsResult<T>>;
  readonly revision: number;
  readonly refreshEpoch: number;
  readonly result: EconomicsResult<T>;
}

export type EconomicsReadState<T> =
  | { readonly kind: "loading" }
  | { readonly kind: "settled"; readonly result: EconomicsResult<T> };

/** While `active` is false no read runs; an unfinished one is aborted and restarts on return. */
export function useEconomicsRead<T>(
  read: (signal: AbortSignal) => Promise<EconomicsResult<T>>,
  refreshEpoch = 0,
  active = true,
) {
  const [revision, setRevision] = useState(0);
  const [settled, setSettled] = useState<Settled<T>>();
  const latest = useRef<Settled<T>>(undefined);
  useEffect(() => {
    const done = latest.current;
    if (
      !active ||
      (done?.read === read && done.revision === revision && done.refreshEpoch === refreshEpoch)
    )
      return;
    const controller = new AbortController();
    let current = true;
    function settle(result: EconomicsResult<T>) {
      if (!current) return;
      latest.current = { read, revision, refreshEpoch, result };
      setSettled(latest.current);
    }
    void read(controller.signal).then(settle, () => settle({ kind: "network-failure" }));
    return () => {
      current = false;
      controller.abort();
    };
  }, [read, revision, refreshEpoch, active]);
  const state: EconomicsReadState<T> =
    settled?.read === read && settled.revision === revision && settled.refreshEpoch === refreshEpoch
      ? { kind: "settled", result: settled.result }
      : { kind: "loading" };
  return { state, refresh: () => setRevision((value) => value + 1) };
}
