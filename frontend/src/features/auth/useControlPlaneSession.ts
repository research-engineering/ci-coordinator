import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import {
  type ControlPlaneLogoutResult,
  type ControlPlaneSessionResult,
  fetchControlPlaneSession,
  isSessionChallenge,
  logoutControlPlaneSession,
} from "../../api/controlPlaneIdentity/client";
import { observeResponses } from "../../api/shared/responseObservation";
import { recoverExclusively } from "./sessionNavigation";

const LOGIN_NAVIGATION_MS = 15_000;
/** A browser clock slightly ahead of the server would otherwise ask before the session ends. */
const EXPIRY_GRACE_MS = 2_000;
/** Leaves time to send or copy input that ends with the session. */
const EXPIRY_WARNING_MS = 60_000;

type SessionState =
  | { readonly kind: "loading" }
  | { readonly kind: "challenged" }
  | { readonly kind: "settled"; readonly result: ControlPlaneSessionResult };

/** `paused` is an anonymous answer received while hidden: it is stale once the page is shown. */
type Recovery = "none" | "paused" | "attempted";

function pause(milliseconds: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    const timer = globalThis.setTimeout(resolve, milliseconds);
    signal.addEventListener(
      "abort",
      () => {
        globalThis.clearTimeout(timer);
        resolve();
      },
      { once: true },
    );
  });
}

/** `signIn` starts the automatic login navigation and reports whether it did. */
export function useControlPlaneSession(signIn?: () => boolean) {
  const [authorityRevision, setAuthorityRevision] = useState(0);
  const [state, setState] = useState<SessionState>({ kind: "loading" });
  const [logoutResult, setLogoutResult] = useState<ControlPlaneLogoutResult>();
  const [loggingOut, setLoggingOut] = useState(false);
  const [recovery, setRecovery] = useState<Recovery>("none");
  const [warned, setWarned] = useState<SessionState>();
  const [interrupted, setInterrupted] = useState(false);
  const beginSignIn = useRef(signIn);
  const generation = useRef(0);
  const logoutIntent = useRef(false);
  const challengedSession = useRef<string | undefined>(undefined);
  const mounted = useRef(false);
  const sessionController = useRef<AbortController | undefined>(undefined);
  const logoutController = useRef<AbortController | undefined>(undefined);

  useLayoutEffect(() => {
    beginSignIn.current = signIn;
  }, [signIn]);

  const check = useCallback((recover: boolean, invalidate = true, delay = 0) => {
    if (logoutIntent.current || sessionController.current) return;
    const controller = new AbortController();
    const { signal } = controller;
    sessionController.current = controller;
    const current = ++generation.current;
    setRecovery("none");
    if (recover) setInterrupted(true);
    setState({ kind: "loading" });
    if (invalidate) setAuthorityRevision((value) => value + 1);
    const admit = async () => {
      const received = await fetchControlPlaneSession(signal);
      if (
        !mounted.current ||
        current !== generation.current ||
        signal.aborted ||
        logoutIntent.current
      )
        return;
      const result: ControlPlaneSessionResult =
        received.kind === "authenticated" && Date.parse(received.session.expiresAt) <= Date.now()
          ? { kind: "invalid-response" }
          : received;
      setState({ kind: "settled", result });
      if (recover && result.kind === "anonymous") {
        const visible = document.visibilityState === "visible";
        setRecovery(visible ? "attempted" : "paused");
        // Other windows wait until the login navigation replaces this document or stalls.
        if (visible && beginSignIn.current?.()) await pause(LOGIN_NAVIGATION_MS, signal);
      }
      if (sessionController.current === controller) sessionController.current = undefined;
    };
    const start = async () => {
      if (delay > 0) await pause(delay, signal);
      if (!signal.aborted) await (recover ? recoverExclusively(signal, admit) : admit());
    };
    void start().catch(() => undefined);
  }, []);

  useEffect(() => {
    mounted.current = true;
    check(false, false);
    return () => {
      mounted.current = false;
      generation.current += 1;
      sessionController.current?.abort();
      sessionController.current = undefined;
      logoutController.current?.abort();
    };
  }, [check]);

  // Subscribe before descendant passive effects capture their first requests.
  useLayoutEffect(() => {
    if (state.kind !== "settled" || state.result.kind !== "authenticated") return;
    const expiresAt = Date.parse(state.result.session.expiresAt);
    const sessionIdentity = state.result.session.csrfToken;
    const expire = () =>
      check(
        true,
        true,
        Math.min(EXPIRY_GRACE_MS, Math.max(0, expiresAt + EXPIRY_GRACE_MS - Date.now())),
      );
    const resume = () => {
      if (document.visibilityState === "visible" && Date.now() >= expiresAt) expire();
    };
    const timer = globalThis.setTimeout(
      expire,
      Math.min(2_147_483_647, Math.max(0, expiresAt - Date.now())),
    );
    const warning = globalThis.setTimeout(
      () => setWarned(state),
      Math.min(2_147_483_647, Math.max(0, expiresAt - EXPIRY_WARNING_MS - Date.now())),
    );
    const stop = observeResponses((request, status) => {
      if (!isSessionChallenge(request, status) || logoutIntent.current || sessionController.current)
        return;
      if (challengedSession.current === sessionIdentity) {
        generation.current += 1;
        setAuthorityRevision((value) => value + 1);
        setRecovery("none");
        setInterrupted(true);
        setState({ kind: "challenged" });
        return;
      }
      challengedSession.current = sessionIdentity;
      check(true);
    });
    document.addEventListener("visibilitychange", resume);
    globalThis.addEventListener("focus", resume);
    return () => {
      globalThis.clearTimeout(timer);
      globalThis.clearTimeout(warning);
      document.removeEventListener("visibilitychange", resume);
      globalThis.removeEventListener("focus", resume);
      stop();
    };
  }, [check, state]);

  useEffect(() => {
    if (recovery === "none") return;
    const resume = () => {
      if (document.visibilityState === "visible") check(true);
    };
    // The page may have been shown between the paused answer and this subscription.
    if (recovery === "paused") resume();
    document.addEventListener("visibilitychange", resume);
    return () => document.removeEventListener("visibilitychange", resume);
  }, [check, recovery]);

  const refresh = useCallback(() => {
    if (logoutController.current) return;
    logoutIntent.current = false;
    challengedSession.current = undefined;
    setLogoutResult(undefined);
    check(false);
  }, [check]);

  const logout = useCallback(() => {
    if (
      state.kind !== "settled" ||
      state.result.kind !== "authenticated" ||
      logoutController.current
    )
      return;
    logoutIntent.current = true;
    generation.current += 1;
    sessionController.current?.abort();
    sessionController.current = undefined;
    setRecovery("none");
    setInterrupted(false);
    setState({ kind: "settled", result: { kind: "anonymous" } });
    setAuthorityRevision((value) => value + 1);
    const controller = new AbortController();
    logoutController.current = controller;
    setLoggingOut(true);
    void logoutControlPlaneSession(state.result.session.csrfToken, controller.signal).then(
      (result) => {
        if (
          !mounted.current ||
          logoutController.current !== controller ||
          controller.signal.aborted
        )
          return;
        logoutController.current = undefined;
        setLoggingOut(false);
        setLogoutResult(result);
        if (result.kind !== "complete" && result.kind !== "anonymous") {
          setState({
            kind: "settled",
            result: { kind: result.kind === "forbidden" ? "invalid-response" : result.kind },
          });
        }
        if (result.kind === "complete") globalThis.location.assign(result.redirectUrl);
      },
      () => undefined,
    );
  }, [state]);

  return {
    /** The current session is about to end. */
    expiring: warned === state,
    /** Admitted access was withdrawn; input and unconfirmed commands from before are gone. */
    interrupted,
    setInterrupted,
    authorityRevision,
    loggingOut,
    logout,
    logoutResult,
    refresh,
    recoveryRequired: recovery !== "none",
    state,
  } as const;
}
