import { type RefObject, useEffect } from "react";

const LANDINGS = ":scope > legend, h1, h2, h3, h4, section[tabindex='-1']";
const UNAVAILABLE = "[hidden], details:not([open]), .loading-state";
const FIELDS = "input, select, textarea";
const PENDING_LIMIT_MS = 1_000;

/**
 * Keep a keyboard position when an update takes the focused control away.
 *
 * A removed control hands focus to the closest content that survived it: a section with
 * tabindex -1 or a heading, never another control, because a held Enter would activate it.
 * A control disabled by its own action gets focus back once it is enabled and no key is held.
 * After a second its container holds the position until then, so the page stays where it is.
 * An operator who moved on is not interrupted, and one who scrolled on is not scrolled back.
 */
export function useFocusContinuity(root: RefObject<HTMLElement | null>) {
  useEffect(() => {
    const region = root.current;
    if (!region) return;
    let control: HTMLElement | undefined;
    let ancestors: HTMLElement[] = [];
    let holder: HTMLElement | undefined;
    let keyHeld = false;
    let scrolled = false;
    let pending: ReturnType<typeof setTimeout> | undefined;

    function track(element: HTMLElement | undefined) {
      clearTimeout(pending);
      pending = undefined;
      release();
      control = element;
      ancestors = [];
      for (let parent = element?.parentElement; parent; parent = parent.parentElement) {
        ancestors.push(parent);
        if (parent === region) break;
      }
    }
    function release() {
      holder?.removeAttribute("tabindex");
      holder = undefined;
    }
    function land() {
      release();
      const targets = ancestors.filter((element) => element.isConnected).map(landing);
      moveFocus(
        targets.find((element) => element !== undefined),
        scrolled,
      );
    }
    function hold() {
      pending = undefined;
      if (!focusIsLost()) return;
      release();
      holder = ancestors.find((element) => !element.matches(":disabled, [tabindex]"));
      moveFocus(holder, true);
    }
    function restore() {
      if (!control || !(focusIsLost() || document.activeElement === holder)) return;
      if (!control.isConnected) land();
      else if (!control.matches(":disabled")) {
        if (!keyHeld) control.focus({ preventScroll: true });
      } else if (focusIsLost()) pending ??= setTimeout(hold, PENDING_LIMIT_MS);
    }
    function focused({ target }: FocusEvent) {
      if (target === holder) return;
      track(target instanceof HTMLElement && region?.contains(target) ? target : undefined);
    }
    function pointed({ target }: PointerEvent) {
      scrolled = false;
      if (!(target instanceof Node && control?.contains(target))) track(undefined);
    }
    function wheeled() {
      scrolled = true;
    }
    function pressed({ key }: KeyboardEvent) {
      keyHeld = true;
      const active = document.activeElement;
      if (scrollsPage(key, active)) scrolled = true;
      else if (startsAction(key, active)) scrolled = false;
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
    document.addEventListener("wheel", wheeled, { passive: true });
    document.addEventListener("keydown", pressed, true);
    document.addEventListener("keyup", released, true);
    return () => {
      clearTimeout(pending);
      updates.disconnect();
      document.removeEventListener("focusin", focused);
      document.removeEventListener("pointerdown", pointed);
      document.removeEventListener("wheel", wheeled);
      document.removeEventListener("keydown", pressed, true);
      document.removeEventListener("keyup", released, true);
    };
  }, [root]);
}

function focusIsLost(): boolean {
  const active = document.activeElement;
  return active === null || active === document.body || active.matches(":disabled");
}

/** The page scrolls by a key that the focused element does not use itself. */
function scrollsPage(key: string, focused: Element | null): boolean {
  if (key === " ") return !focused?.matches(`button, summary, ${FIELDS}`);
  if (key === "ArrowDown" || key === "ArrowUp") return !focused?.matches(FIELDS);
  return ["End", "Home", "PageDown", "PageUp"].includes(key);
}

/** Tab moves to a control, Enter and Space use it; any other key, such as Control, does neither. */
function startsAction(key: string, focused: Element | null): boolean {
  if (key === "Tab" || key === " ") return true;
  return key === "Enter" && focused instanceof HTMLElement && focused.tabIndex >= 0;
}

function landing(container: HTMLElement): HTMLElement | undefined {
  if (container.matches("section[tabindex='-1']")) return container;
  return Array.from(container.querySelectorAll<HTMLElement>(LANDINGS)).find(
    (element) => element.closest(UNAVAILABLE) === null,
  );
}

function moveFocus(target: HTMLElement | undefined, preventScroll: boolean) {
  if (target && !target.hasAttribute("tabindex")) target.tabIndex = -1;
  target?.focus({ preventScroll });
}
