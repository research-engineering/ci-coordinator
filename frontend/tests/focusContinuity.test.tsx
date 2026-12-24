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

test("a control that stays disabled yields to its heading", async () => {
  const view = render(<Shell>{action()}</Shell>);
  button("Action").focus();
  await show(view, action(true));
  await act(() => vi.advanceTimersByTimeAsync(999));
  expect(heading("Panel")).not.toHaveFocus();
  await act(() => vi.advanceTimersByTimeAsync(1));
  expect(heading("Panel")).toHaveFocus();
  await show(view, action());
  expect(heading("Panel")).toHaveFocus();
});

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
