import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test, vi } from "vitest";
import type { GovernanceBaselineApprovalResult } from "../src/api/governanceBaseline/client";
import type { WorkbenchSnapshot } from "../src/api/workbench/schema";
import { IdentityDisclosure } from "../src/components/IdentityDisclosure";
import { StatePanel } from "../src/components/StatePanel";
import { shortIdentity } from "../src/domain/format";
import { EconomicsError } from "../src/features/ciEconomics/EconomicsControls";
import { ReportComparisonPanel } from "../src/features/ciEconomics/ReportComparisonPanel";
import { EvidenceTabs } from "../src/features/workbench/EvidenceTabs";
import { GovernanceBaselineApprovalControl } from "../src/features/workbench/GovernanceBaselineApprovalControl";
import { GovernanceBaselineEvidence } from "../src/features/workbench/GovernanceBaselineEvidence";
import { RepositoryCatalog } from "../src/features/workbench/RepositoryCatalog";
import { WorkbenchEvidence } from "../src/features/workbench/WorkbenchEvidence";
import { WorkbenchSummary } from "../src/features/workbench/WorkbenchSummary";
import { WorkflowDiscoveryPanel } from "../src/features/workbench/WorkflowDiscoveryPanel";
import { economicsReport, economicsSource } from "./economicsConsoleFixture";
import {
  applyStylesheets,
  installationCatalogFixture,
  repositoryFixture,
  repositoryPageFixture,
  workbenchFixture,
  workflowDiscoveryFixture,
} from "./fixture";
import {
  governanceBaselineApprovalFixture,
  governanceBaselineRecordFixture,
} from "./governanceBaselineFixture";

afterEach(() => vi.unstubAllGlobals());

test.each(["ready", "denied"] as const)("copies the full identity: %s", async (outcome) => {
  const user = userEvent.setup();
  const write = vi.spyOn(navigator.clipboard, "writeText");
  if (outcome === "ready") write.mockResolvedValue();
  else write.mockRejectedValue(new Error("Clipboard denied"));
  const value = "abcdef0123456789".repeat(4);
  render(<IdentityDisclosure value={value} />);
  await user.click(screen.getByRole("button", { name: `Copy identifier ${shortIdentity(value)}` }));
  expect(write).toHaveBeenCalledExactlyOnceWith(value);
  expect(await screen.findByRole("status")).toHaveTextContent(
    outcome === "ready" ? "Copied" : "Copy unavailable. Select the full identifier.",
  );
  await user.click(screen.getByLabelText(`Inspect identifier ${shortIdentity(value)}`));
  expect(screen.getByText(value, { exact: true })).toBeVisible();
});

test("an old clipboard result cannot label a new identity copied", async () => {
  const user = userEvent.setup();
  const pending = Promise.withResolvers<void>();
  vi.spyOn(navigator.clipboard, "writeText").mockReturnValue(pending.promise);
  const view = render(<IdentityDisclosure value="first-identity" />);
  await user.click(screen.getByRole("button", { name: "Copy identifier first-identity" }));
  expect(screen.getByRole("button")).toBeDisabled();
  view.rerender(<IdentityDisclosure value="second-identity" />);
  await act(async () => pending.resolve());
  expect(screen.getByRole("status")).toBeEmptyDOMElement();
  expect(screen.getByRole("button", { name: "Copy identifier second-identity" })).toBeEnabled();
});

test("governance and workflow evidence gives access to every identifier in full", async () => {
  applyStylesheets("workbench", "governanceObservation", "workflowDiscovery");
  const baseline = governanceBaselineRecordFixture();
  const report = workflowDiscoveryFixture();
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => Response.json(report)),
  );
  render(
    <>
      <GovernanceBaselineEvidence record={baseline} />
      <WorkflowDiscoveryPanel
        authorityRevision={0}
        expectedActive={null}
        onConfirmed={vi.fn()}
        onRefreshSnapshot={vi.fn()}
        scope={{ installationId: 1, repositoryId: 1, limit: 25 }}
        session={undefined}
        snapshotLoading={false}
        snapshotReadRevision={0}
      />
    </>,
  );
  await userEvent.click(await screen.findByText("Exact source set"));
  for (const disclosure of screen.getAllByLabelText(/^Inspect identifier /))
    await userEvent.click(disclosure);
  for (const value of [
    baseline.pointer.stateDigest,
    report.sources[0]?.blobSha ?? "",
    report.revision,
  ]) {
    const shown = screen.getByText(value);
    expect(shown).toBeVisible();
    expect(getComputedStyle(shown).textOverflow).not.toBe("ellipsis");
  }
});

test("catalog names that differ only at the end stay distinguishable", async () => {
  applyStylesheets("workbench");
  const names = ["blue", "green"].map((suffix) => `${"shared-prefix-".repeat(6)}${suffix}`);
  const page = repositoryPageFixture({
    repositories: names.map((name, index) =>
      repositoryFixture({
        fullName: `example-org/${name}`,
        name,
        scope: { installationId: 1, repositoryId: index + 1 },
      }),
    ),
    totalCount: names.length,
  });
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) =>
      Response.json(request.url.includes("/repositories") ? page : installationCatalogFixture()),
    ),
  );
  render(<RepositoryCatalog itemLimit={10} onSelect={vi.fn()} />);
  for (const name of names) {
    const cell = (await screen.findByText(name)).closest("td");
    if (!cell) throw new Error("The repository name is outside the catalog table");
    expect(getComputedStyle(cell).overflowWrap).toBe("break-word");
    for (const label of within(cell).getAllByText(/./)) {
      const { overflow, textOverflow, whiteSpace } = getComputedStyle(label);
      expect([overflow, textOverflow, whiteSpace]).not.toContain("hidden");
      expect([overflow, textOverflow, whiteSpace]).not.toContain("ellipsis");
      expect([overflow, textOverflow, whiteSpace]).not.toContain("nowrap");
    }
  }
});

test("forced colors keep an edge only on the current page and tab", () => {
  applyStylesheets("workbench");
  // jsdom does not match media queries, so the forced-colors rules are applied directly.
  const forced = [...document.styleSheets]
    .flatMap((sheet) => [...sheet.cssRules])
    .filter((rule) => rule instanceof CSSMediaRule)
    .filter((rule) => rule.conditionText === "(forced-colors: active)")
    .flatMap((rule) => [...rule.cssRules].map((inner) => inner.cssText));
  const style = document.createElement("style");
  style.textContent = forced.join("\n");
  document.head.append(style);
  render(
    <>
      <aside className="sidebar">
        <nav>
          <a href="/workbench" aria-current="page">
            Current page
          </a>
          <a href="/workbench">Other page</a>
        </nav>
      </aside>
      <EvidenceTabs selected="runs" onSelect={vi.fn()} />
    </>,
  );
  // Only system colors survive in this mode; any other color is painted alike everywhere.
  const [current, other] = ["Highlight", "Canvas"].map((name) => {
    const probe = document.body.appendChild(document.createElement("span"));
    probe.style.color = name;
    return getComputedStyle(probe).color;
  });
  const links = screen.getAllByRole("link");
  expect(links.map((link) => getComputedStyle(link).borderLeftColor)).toEqual([current, other]);
  const tabs = screen.getAllByRole("tab");
  expect(tabs.map((tab) => getComputedStyle(tab).borderBottomColor)).toEqual(
    tabs.map((tab) => (tab.getAttribute("aria-selected") === "true" ? current : other)),
  );
});

test("the scrolling sidebar regions cannot clip a focus outline", () => {
  applyStylesheets("base", "workbench");
  render(
    <aside className="sidebar">
      <nav>
        <a href="/workbench">Repositories</a>
      </nav>
      <section className="sidebar-account" aria-label="Administrator account">
        <a href="/login" className="button">
          Sign in
        </a>
      </section>
    </aside>,
  );
  // An outline is three pixels wide and starts at its offset from the border.
  const reach = (name: string) =>
    3 + Number.parseFloat(getComputedStyle(screen.getByRole("link", { name })).outlineOffset);
  expect(getComputedStyle(screen.getByRole("navigation")).overflowY).toBe("auto");
  expect(reach("Repositories")).toBeLessThanOrEqual(0);
  const account = getComputedStyle(screen.getByRole("region"));
  expect(account.overflowY).toBe("auto");
  for (const inset of [account.paddingLeft, account.paddingRight, account.paddingBottom])
    expect(Number.parseFloat(inset)).toBeGreaterThanOrEqual(reach("Sign in"));
});

test("a disclosure without the native marker draws an arrow that follows its state", () => {
  applyStylesheets("workbench", "governanceObservation", "workflowDiscovery");
  const declared = new Map<string, string>();
  for (const sheet of document.styleSheets)
    for (const rule of sheet.cssRules)
      if (rule instanceof CSSStyleRule)
        for (const selector of rule.selectorText.split(/,\s*/))
          declared.set(selector, (declared.get(selector) ?? "") + rule.style.cssText);
  const unmarked = [...declared].flatMap(([selector, style]) =>
    / > summary$/.test(selector) && /display: (?!list-item)|list-style: none/.test(style)
      ? [selector]
      : [],
  );
  expect(unmarked).toContain(".governance-rule > summary");
  expect(unmarked).toContain(".policy-source > summary");
  for (const selector of unmarked) {
    expect(declared.get(`${selector}::before`), selector).toMatch(/transform: rotate\(-45deg\)/);
    const open = selector.replace(" > summary", "[open] > summary::before");
    expect(
      declared.get(open) ?? declared.get(".workflow-discovery details[open] > summary::before"),
      selector,
    ).toMatch(/transform: rotate\(45deg\)/);
  }
});

test("ledger revisions are identifiers, not grouped quantities", () => {
  render(<WorkbenchSummary snapshot={workbenchFixture({ ledgerRevision: 1284 })} />);
  expect(screen.getByText("1284")).toBeVisible();
  expect(screen.queryByText("1,284")).not.toBeInTheDocument();
});

test.each(["plans", "runs", "overrides", "configEpochs", "auditEvents"] as const)(
  "truncation of %s is disclosed in the summary and only in its own section",
  (section) => {
    const complete = workbenchFixture();
    const truncated = workbenchFixture({ truncated: { ...complete.truncated, [section]: true } });
    const warning = "One or more sections reached the requested item limit.";

    const summary = render(<WorkbenchSummary snapshot={complete} />);
    expect(screen.queryByText(warning)).not.toBeInTheDocument();
    summary.rerender(<WorkbenchSummary snapshot={truncated} />);
    expect(screen.getByRole("status")).toHaveTextContent(warning);

    const sections = Object.keys(complete.truncated) as (keyof typeof complete.truncated)[];
    for (const shown of sections) {
      const evidence = render(<WorkbenchEvidence snapshot={truncated} section={shown} />);
      expect(screen.queryAllByText("truncated")).toHaveLength(shown === section ? 1 : 0);
      evidence.unmount();
    }
  },
);

const evidenceRows: Pick<
  WorkbenchSnapshot,
  "auditEvents" | "configEpochs" | "overrides" | "plans" | "runs"
> = {
  auditEvents: [
    {
      actor: "auditor",
      auditEventId: "audit-event",
      createdAt: "2026-07-18T08:00:00Z",
      eventHash: "event-hash",
      eventType: "config-epoch-registration/v1",
      payload: null,
      payloadHash: "payload-hash",
      previousEventHash: null,
      sequence: 7,
      subjectId: "audit-subject",
      subjectType: "config_epoch",
    },
  ],
  configEpochs: [
    {
      active: false,
      activeRevision: null,
      compiledSchemaId: "compiled",
      documentHash: "document-hash",
      documentProfileId: "document",
      documentSchemaId: "document-schema",
      epochHash: "epoch-hash",
      epochId: "epoch",
      semanticProfileId: "semantic",
      sourceFormat: "yaml-1.2",
      sourceHash: "source-hash",
    },
  ],
  overrides: [
    {
      active: true,
      actor: "operator",
      appliedAt: "2026-07-18T08:00:00Z",
      auditEventId: "override-event",
      expiresAt: "2026-07-18T09:00:00Z",
      kind: "force_full_ci",
      operationId: "operation",
      overrideId: "override",
      reason: "incident containment",
      subjectId: "override-subject",
    },
  ],
  plans: [
    {
      baseSha: "a".repeat(40),
      catalogHash: null,
      eventName: "pull_request",
      executionMode: "full-ci",
      expiresAt: "2026-07-18T09:00:00Z",
      fallbackReason: "unknown surface",
      headSha: "plan-head",
      issuedAt: "2026-07-18T08:00:00Z",
      omittedObligationIds: [],
      planId: "plan",
      productionAdmissionReceiptId: null,
      profiles: [],
      recordId: "record",
      ref: "refs/pull/1/head",
      requestId: "request",
      runAttempt: 1,
      selectedObligationIds: [],
      selectedWitnessIds: ["one", "two"],
      targetRegistryHash: null,
      testManifestId: null,
      verifiedPlanId: null,
      workflowRunId: 1,
    },
  ],
  runs: [
    {
      attemptCount: 2,
      baseSha: "a".repeat(40),
      claimGeneration: 1,
      contractHash: "contract",
      createdAt: "2026-07-18T08:00:00Z",
      deadlineAt: "2026-07-18T09:00:00Z",
      eventName: "push",
      findings: [{ kind: "warning", message: "bounded", signalId: null }],
      headSha: "b".repeat(40),
      leaseActive: false,
      leaseExpiresAt: null,
      maxAttempts: 8,
      nextAttemptAt: "2026-07-18T08:05:00Z",
      ref: "refs/heads/master",
      revision: 5,
      runAttempt: 1,
      state: "conflict",
      subjectId: "run-subject",
      workflowRunId: 1,
    },
  ],
};

test.each([
  [
    "plans",
    {
      Fallback: "unknown surface",
      Head: "plan-head",
      Issued: "18 Jul 2026, 08:00:00 UTC",
      Mode: "full-ci",
      Plan: "plan",
      Ref: "refs/pull/1/head",
      Witnesses: "2",
    },
  ],
  [
    "runs",
    {
      Attempt: "2/8",
      Deadline: "18 Jul 2026, 09:00:00 UTC",
      Event: "push",
      Findings: "1",
      Revision: "5",
      State: "conflict",
      Subject: "run-subject",
    },
  ],
  [
    "overrides",
    {
      Actor: "operator",
      Applied: "18 Jul 2026, 08:00:00 UTC",
      Kind: "force full ci",
      Override: "override",
      Reason: "incident containment",
      State: "active",
    },
  ],
  [
    "configEpochs",
    {
      Epoch: "epoch",
      Format: "yaml-1.2",
      Revision: "-",
      "Source hash": "source-hash",
      State: "inactive",
    },
  ],
  [
    "auditEvents",
    {
      Actor: "auditor",
      Created: "18 Jul 2026, 08:00:00 UTC",
      Event: "config-epoch-registration/v1",
      Hash: "event-hash",
      Sequence: "7",
      Subject: "audit-subject",
    },
  ],
] as const)("%s evidence shows each retained value under its own heading", (section, expected) => {
  render(<WorkbenchEvidence snapshot={workbenchFixture(evidenceRows)} section={section} />);
  const headings = screen.getAllByRole("columnheader").map((heading) => heading.textContent);
  const cells = screen.getAllByRole("cell").map((cell) => cell.textContent);
  expect(Object.fromEntries(headings.map((heading, index) => [heading, cells[index]]))).toEqual(
    expected,
  );
});

test("evidence tabs move selection and focus with the keyboard", async () => {
  const user = userEvent.setup();
  const onSelect = vi.fn();
  const view = render(<EvidenceTabs selected="plans" onSelect={onSelect} />);
  const press = async (key: string, tab: Parameters<typeof onSelect>[0], name: string) => {
    await user.keyboard(key);
    expect(onSelect).toHaveBeenLastCalledWith(tab);
    view.rerender(<EvidenceTabs selected={tab} onSelect={onSelect} />);
    const selected = screen.getByRole("tab", { name });
    expect(selected).toHaveFocus();
    expect(selected).toHaveAttribute("aria-selected", "true");
    expect(selected).toHaveAttribute("tabindex", "0");
  };
  screen.getByRole("tab", { name: "Plans" }).focus();
  await press("{ArrowLeft}", "overrides", "Overrides");
  await press("{ArrowRight}", "plans", "Plans");
  await press("{ArrowRight}", "runs", "Runs");
  await press("{End}", "overrides", "Overrides");
  await press("{Home}", "plans", "Plans");
  await user.keyboard("{ArrowDown}");
  expect(onSelect).toHaveBeenCalledTimes(5);
});

test.each([
  ["comparable", []],
  ["incomparable", ["source_sha", "producer"]],
] as const)("%s reports keep their identities and never claim a cause", async (_name, reasons) => {
  const baseline = economicsReport();
  const slower = economicsReport(economicsSource(4202));
  const [system, user, elapsed] = slower.payload.measurements;
  if (!system || !user || !elapsed) throw new Error("fixture counters missing");
  const treatment = {
    ...slower,
    payload: { ...slower.payload, measurements: [{ ...system, value: 4 }, user, elapsed] },
  };
  vi.stubGlobal(
    "fetch",
    vi.fn(async () =>
      Response.json({
        schemaVersion: "ci-economics-report-comparison/v1",
        ok: true,
        baseline,
        treatment,
        pairDigest: "a".repeat(64),
        mismatches: reasons,
        coverageStatus: "not_verified",
        causalStatus: "not_established",
        differences:
          reasons.length > 0
            ? []
            : baseline.payload.measurements.map(({ counter, scope, value }) => ({
                counter,
                unit: "microsecond",
                scope,
                reduction: counter === "cpu_system" ? 6 : 0,
                relativeReduction: {
                  numerator: counter === "cpu_system" ? 6 : 0,
                  denominator: value,
                },
              })),
      }),
    ),
  );
  render(<ReportComparisonPanel baseline={baseline} treatment={treatment} />);
  expect(
    await screen.findByText("Coverage: not verified / Causal effect: not established"),
  ).toBeVisible();
  expect(screen.getByText(/^Run 4201, attempt/)).toBeVisible();
  expect(screen.getByText(/^Run 4202, attempt/)).toBeVisible();
  if (reasons.length === 0) {
    expect(screen.getByText("6 us reduction")).toBeVisible();
    expect(screen.getByText("6 / 10 relative reduction")).toBeVisible();
    expect(screen.queryByText("Reports are not comparable")).not.toBeInTheDocument();
  } else {
    const status = screen.getByRole("status");
    expect(status).toHaveTextContent("Reports are not comparable");
    expect(within(status).getAllByRole("listitem")).toHaveLength(reasons.length);
    expect(screen.queryByText(/relative reduction/)).not.toBeInTheDocument();
  }
});

function renderApproval(result: GovernanceBaselineApprovalResult, uncertain = false) {
  const onRetry = vi.fn();
  const onSubmit = vi.fn();
  const reason = "Adopt repository governance";
  render(
    <GovernanceBaselineApprovalControl
      baseline={null}
      canApprove
      csrfToken={"c".repeat(43)}
      disabled={false}
      onReasonChange={vi.fn()}
      onRetry={onRetry}
      onSubmit={onSubmit}
      reason={reason}
      submission={{
        kind: "settled",
        binding: "binding",
        command: {
          expectedActive: null,
          expectedStateDigest: "a".repeat(64),
          operationId: "00000000-0000-4000-8000-000000000000",
          reason,
          scope: { installationId: 1, repositoryId: 1 },
        },
        receiptContext: "receipt",
        result,
        uncertain,
      }}
    />,
  );
  return { onRetry, onSubmit };
}

test.each([
  ["accepted", "Expected governance state approved"],
  ["duplicate", "Approval already retained"],
  ["unchanged", "Expected governance state unchanged"],
] as const)("a retained %s approval is named without another command", (state, label) => {
  renderApproval({ kind: "complete", approval: governanceBaselineApprovalFixture({ state }) });
  expect(screen.getByRole("status")).toHaveTextContent(label);
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Retry baseline approval" })).toBeNull();
});

test.each([
  ["unauthenticated", "Session expired", false],
  ["forbidden", "Configure role and access to this repository are required", false],
  ["stale", "Observed governance changed", false],
  ["baseline_conflict", "Approved baseline changed", false],
  ["operation_conflict", "conflicts with retained evidence", false],
  ["invalid-response", "Baseline response rejected", false],
  ["overloaded", "Baseline service is busy", true],
  ["unavailable", "Baseline service unavailable", true],
  ["network-failure", "No baseline response received", true],
] as const)("a failed approval explains %s as %s with retry=%s", async (kind, label, retryable) => {
  const { onRetry, onSubmit } = renderApproval({ kind }, retryable && kind !== "overloaded");
  expect(screen.getByRole("alert")).toHaveTextContent(label);
  const retry = screen.queryByRole("button", { name: "Retry baseline approval" });
  expect(retry !== null).toBe(retryable);
  if (retry) await userEvent.click(retry);
  expect(onRetry).toHaveBeenCalledTimes(retryable ? 1 : 0);
  expect(onSubmit).not.toHaveBeenCalled();
});

test("unvalidated repository data offers recovery without claiming success", async () => {
  const retry = vi.fn();
  render(<StatePanel kind="invalid-response" onRetry={retry} />);
  expect(screen.getByRole("heading", { name: "Response rejected" })).toBeVisible();
  expect(screen.getByText(/The repository data could not be validated/)).toHaveTextContent(
    "contact an administrator",
  );
  await userEvent.click(screen.getByRole("button", { name: "Retry" }));
  expect(retry).toHaveBeenCalledTimes(1);
});

test.each([
  ["not-found", "Run unavailable for registration"],
  ["network-failure", "Registration could not be confirmed"],
  ["invalid-response", "Registration response could not be validated"],
] as const)(
  "registration keeps an uncertain %s outcome separate from reading",
  async (kind, label) => {
    const retry = vi.fn();
    render(<EconomicsError failure={{ kind }} operation="register" onRetry={retry} />);
    expect(screen.getByRole("alert")).toHaveTextContent(label);
    expect(screen.queryByText("Evidence is not retained")).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(retry).toHaveBeenCalledTimes(1));
  },
);
