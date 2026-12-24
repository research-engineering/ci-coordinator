import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { type ReactNode, useRef } from "react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { LoadingState } from "../src/components/LoadingState";
import { useFocusContinuity } from "../src/components/useFocusContinuity";

beforeEach(() => {
  vi.useFakeTimers();
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.useRealTimers();
});

function Shell({ children }: { readonly children: ReactNode }) {
  const content = useRef<HTMLElement>(null);
  useFocusContinuity(content);
  return (
    <>
      <button type="button">Outside</button>
      <main ref={content}>
        <h1>Console</h1>
        {children}
      </main>
    </>
  );
}
async function show(view: ReturnType<typeof render>, children: ReactNode) {
  view.rerender(<Shell>{children}</Shell>);
  await act(async () => {});
}
const button = (name: string) => screen.getByRole("button", { name });
const heading = (name: string) => screen.getByRole("heading", { name });
const action = (disabled = false) => (
  <section>
    <h2>Panel</h2>
    <button type="button" disabled={disabled}>
      Action
    </button>
    <button type="button">Other</button>
  </section>
);

test("a removed control hands focus to the first rendered heading that survived nearest to it", async () => {
  const panel = (content: ReactNode) => (
    <section>
      <h2>Runs</h2>
      <div>{content}</div>
    </section>
  );
  const view = render(<Shell>{panel(<button type="button">Open</button>)}</Shell>);
  expect(document.body).toHaveFocus();
  button("Open").focus();
  await show(view, panel(<LoadingState label="Loading evidence" />));
  expect(heading("Runs")).toHaveFocus();
  await show(view, panel(<button type="button">Open</button>));
  expect(heading("Runs")).toHaveFocus();
  button("Open").focus();
  await show(
    view,
    panel(
      <>
        <h3 hidden>Hidden panel</h3>
        <details>
          <summary>Settings</summary>
          <h3>Collapsed settings</h3>
        </details>
        <h3>Run 101</h3>
        <button type="button">Back</button>
      </>,
    ),
  );
  expect(heading("Run 101")).toHaveFocus();
});

test("a declared landing section and a field set legend are preferred to a distant heading", async () => {
  const rows = (names: readonly string[]) => (
    <>
      <fieldset>
        <legend>Mappings</legend>
        {names.map((name) => (
          <div key={name}>
            <button type="button">{name}</button>
          </div>
        ))}
      </fieldset>
      <section aria-label="Results" tabIndex={-1}>
        {names.map((name) => (
          <a key={name} href={`#${name}`}>
            {name}
          </a>
        ))}
      </section>
    </>
  );
  const view = render(<Shell>{rows(["first", "second"])}</Shell>);
  button("second").focus();
  await show(view, rows(["first"]));
  expect(screen.getByText("Mappings")).toHaveFocus();
  screen.getByRole("link", { name: "first" }).focus();
  await show(view, rows([]));
  expect(screen.getByRole("region", { name: "Results" })).toHaveFocus();
});

test("a control disabled by its own action gets focus back only after the key is released", async () => {
  const view = render(<Shell>{action()}</Shell>);
  const control = button("Action");
  control.focus();
  fireEvent.keyDown(control, { key: "Enter" });
  await show(view, action(true));
  // A browser moves focus from a disabled control to the body; jsdom keeps it on the control.
  const active = vi.spyOn(document, "activeElement", "get").mockReturnValue(document.body);
  const focus = vi.spyOn(control, "focus");
  await show(view, action());
  expect(focus).not.toHaveBeenCalled();
  fireEvent.keyUp(document.body, { key: "Enter" });
  expect(focus).toHaveBeenCalledOnce();
  active.mockRestore();
});

test("the container of a disabled control holds its position until it is enabled", async () => {
  const view = render(<Shell>{action()}</Shell>);
  const control = button("Action");
  const container = control.parentElement;
  if (!container) throw new Error("The control has no container");
  const focus = vi.spyOn(HTMLElement.prototype, "focus");
  control.focus();
  await show(view, action(true));
  await act(() => vi.advanceTimersByTimeAsync(999));
  expect(container).not.toHaveFocus();
  await act(() => vi.advanceTimersByTimeAsync(1));
  expect(container).toHaveFocus();
  fireEvent.keyDown(container, { key: "Enter" });
  await show(view, action());
  expect(container).toHaveFocus();
  fireEvent.keyUp(container, { key: "Enter" });
  expect(control).toHaveFocus();
  expect(container).not.toHaveAttribute("tabindex");
  // Neither move scrolls the page away from the place where the operator acted.
  expect(focus.mock.calls).toEqual([[], [{ preventScroll: true }], [{ preventScroll: true }]]);
});

test("a disabled field set does not hold the position of its own control", async () => {
  const fields = (disabled: boolean) => (
    <form aria-label="Settings">
      <fieldset disabled={disabled}>
        <button type="button">Add</button>
      </fieldset>
    </form>
  );
  const view = render(<Shell>{fields(false)}</Shell>);
  button("Add").focus();
  await show(view, fields(true));
  await act(() => vi.advanceTimersByTimeAsync(1_000));
  expect(screen.getByRole("form", { name: "Settings" })).toHaveFocus();
  await show(view, fields(false));
  expect(button("Add")).toHaveFocus();
});

const key = (name: string) => () =>
  fireEvent.keyDown(document.activeElement ?? document.body, { key: name });
const interim: readonly (readonly [string, boolean, () => unknown])[] = [
  ["nothing else", false, () => undefined],
  ["a second of waiting", false, () => act(() => vi.advanceTimersByTimeAsync(1_000))],
  ["a wheel turn", true, () => fireEvent.wheel(document.body)],
  [
    "a scrolling key",
    true,
    async () => {
      await act(() => vi.advanceTimersByTimeAsync(1_000));
      key("PageDown")();
    },
  ],
  [
    "repeated and modifier keys",
    false,
    async () => {
      await act(() => vi.advanceTimersByTimeAsync(1_000));
      key("Enter")();
      key("Control")();
    },
  ],
  [
    "a wheel turn and a repeated key",
    true,
    async () => {
      await act(() => vi.advanceTimersByTimeAsync(1_000));
      fireEvent.wheel(document.body);
      key("Enter")();
    },
  ],
];
test.each(interim)(
  "a control removed after %s hands focus to its heading with scrolling prevented: %s",
  async (_, preventScroll, happen) => {
    const view = render(<Shell>{action()}</Shell>);
    button("Action").focus();
    fireEvent.keyDown(button("Action"), { key: "Enter" });
    fireEvent.keyUp(button("Action"), { key: "Enter" });
    await show(view, action(true));
    await happen();
    const focus = vi.spyOn(heading("Panel"), "focus");
    await show(
      view,
      <section>
        <h2>Panel</h2>
      </section>,
    );
    expect(focus).toHaveBeenCalledOnce();
    expect(focus.mock.lastCall?.[0]?.preventScroll ?? false).toBe(preventScroll);
    expect(heading("Panel")).toHaveFocus();
  },
);

const controls = {
  button: <button type="button">Action</button>,
  link: <a href="#run">Action</a>,
  field: <input />,
};
test.each([
  ["button", ["PageDown"], true],
  ["button", ["PageUp"], true],
  ["button", ["ArrowDown"], true],
  ["button", ["ArrowUp"], true],
  ["button", ["Home"], true],
  ["button", ["End"], true],
  ["button", ["PageDown", "Control"], true],
  ["button", ["PageDown", "Enter"], false],
  ["button", ["PageDown", " "], false],
  ["button", ["PageDown", "Tab"], false],
  ["button", ["Control"], false],
  ["link", [" "], true],
  ["field", ["ArrowDown"], false],
  ["field", [" "], false],
  ["field", ["PageDown"], true],
] as const)(
  "an enabled %s removed after the keys %j hands focus to its heading with scrolling prevented: %s",
  async (name, keys, preventScroll) => {
    const panel = (control?: ReactNode) => (
      <section>
        <h2>Panel</h2>
        {control}
      </section>
    );
    const view = render(<Shell>{panel(controls[name])}</Shell>);
    heading("Panel").parentElement?.querySelector<HTMLElement>("button, a, input")?.focus();
    key("Enter")();
    for (const next of keys) key(next)();
    const focus = vi.spyOn(heading("Panel"), "focus");
    await show(view, panel());
    expect(focus).toHaveBeenCalledOnce();
    expect(focus.mock.lastCall?.[0]?.preventScroll ?? false).toBe(preventScroll);
  },
);

test.each(["Other", "Outside"])("focus moved to %s is not taken back", async (name) => {
  const view = render(<Shell>{action()}</Shell>);
  button("Action").focus();
  await show(view, action(true));
  button(name).focus();
  await show(view, action());
  await act(() => vi.advanceTimersByTimeAsync(2_000));
  expect(button(name)).toHaveFocus();
});

test("a pointer press elsewhere releases the lost position", async () => {
  const view = render(<Shell>{action()}</Shell>);
  button("Action").focus();
  await show(view, action(true));
  fireEvent.pointerDown(heading("Console"));
  await show(view, action());
  await show(view, <p>Replaced</p>);
  await act(() => vi.advanceTimersByTimeAsync(2_000));
  expect(document.body).toHaveFocus();
});
