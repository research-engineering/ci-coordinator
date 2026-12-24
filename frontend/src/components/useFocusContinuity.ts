import { type RefObject, useEffect } from "react";

const LANDINGS = ":scope > legend, h1, h2, h3, h4, section[tabindex='-1']";
const UNAVAILABLE = "[hidden], details:not([open]), .loading-state";
const PENDING_LIMIT_MS = 1_000;

/**
 * Keep a keyboard position when an update takes the focused control away.
 *
 * A removed control hands focus to the closest content that survived it: a section with
 * tabindex -1 or a heading, never another control, because a held Enter would activate it.
 * A control disabled by its own action gets focus back once it is enabled and no key is held,
 * or yields to that same content after a second. An operator who moved on is not interrupted.
 */
export function useFocusContinuity(root: RefObject<HTMLElement | null>) {
  useEffect(() => {
    const region = root.current;
    if (!region) return;
    let control: HTMLElement | undefined;
    let ancestors: HTMLElement[] = [];
    let keyHeld = false;
    let pending: ReturnType<typeof setTimeout> | undefined;

    function track(element: HTMLElement | undefined) {
      clearTimeout(pending);
      pending = undefined;
      control = element;
      ancestors = [];
      for (let parent = element?.parentElement; parent; parent = parent.parentElement) {
        ancestors.push(parent);
        if (parent === region) break;
      }
    }
    function land() {
      if (!focusIsLost()) return;
      const target = ancestors.filter((element) => element.isConnected).map(landing);
      target.find((element) => element !== undefined)?.focus();
    }
    function restore() {
      if (!control || !focusIsLost()) return;
      if (!control.isConnected) land();
      else if (control.matches(":disabled")) pending ??= setTimeout(land, PENDING_LIMIT_MS);
      else if (!keyHeld) control.focus();
    }
    function focused({ target }: FocusEvent) {
      track(target instanceof HTMLElement && region?.contains(target) ? target : undefined);
    }
    function pointed({ target }: PointerEvent) {
      if (!(target instanceof Node && control?.contains(target))) track(undefined);
    }
    function pressed() {
      keyHeld = true;
    }
    function released() {
      keyHeld = false;
      restore();
    }
    const updates = new MutationObserver(restore);
    updates.observe(region, {
      attributeFilter: ["disabled"],
      childList: true,
      subtree: true,
    });
    document.addEventListener("focusin", focused);
    document.addEventListener("pointerdown", pointed);
    document.addEventListener("keydown", pressed, true);
    document.addEventListener("keyup", released, true);
    return () => {
      clearTimeout(pending);
      updates.disconnect();
      document.removeEventListener("focusin", focused);
      document.removeEventListener("pointerdown", pointed);
      document.removeEventListener("keydown", pressed, true);
      document.removeEventListener("keyup", released, true);
    };
  }, [root]);
}

function focusIsLost(): boolean {
  const active = document.activeElement;
  return active === null || active === document.body || active.matches(":disabled");
}

function landing(container: HTMLElement): HTMLElement | undefined {
  const target = container.matches("section[tabindex='-1']")
    ? container
    : Array.from(container.querySelectorAll<HTMLElement>(LANDINGS)).find(
        (element) => element.closest(UNAVAILABLE) === null,
      );
  if (target && !target.hasAttribute("tabindex")) target.tabIndex = -1;
  return target;
}
