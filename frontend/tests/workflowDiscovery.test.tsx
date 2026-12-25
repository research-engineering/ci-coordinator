import { render, screen, within } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import type { WorkflowDiscoveryReport } from "../src/api/workflowDiscovery/schema";
import { WorkflowDiscoveryEvidence } from "../src/features/workbench/WorkflowDiscoveryEvidence";
import { WorkflowDiscoveryInventory } from "../src/features/workbench/WorkflowDiscoveryInventory";
import { WorkflowDiscoveryPanel } from "../src/features/workbench/WorkflowDiscoveryPanel";
import { WorkflowDiscoveryProposal } from "../src/features/workbench/WorkflowDiscoveryProposal";
import { workflowDiscoveryFixture } from "./fixture";

type WorkflowItem = WorkflowDiscoveryReport["workflows"][number];
type JobItem = WorkflowItem["jobs"][number];
type UnknownItem = WorkflowDiscoveryReport["unknowns"][number];

const scope = { installationId: 1, limit: 10, repositoryId: 1 } as const;

afterEach(() => vi.unstubAllGlobals());

test("an oversized report names the supported size and the futility of a retry", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () =>
      Response.json({ error: "report_limit_exceeded", ok: false }, { status: 503 }),
    ),
  );
  render(
    <WorkflowDiscoveryPanel
      authorityRevision={0}
      expectedActive={undefined}
      onConfirmed={vi.fn()}
      onRefreshSnapshot={vi.fn()}
      scope={scope}
      session={undefined}
      snapshotLoading={false}
      snapshotReadRevision={0}
    />,
  );

  expect(await screen.findByText("Discovery unavailable")).toBeVisible();
  expect(screen.getByText(/256 jobs or 4\.5 MiB/)).toHaveTextContent("cannot succeed");
});

test("job cells separate an unknown value from an undeclared one", () => {
  const undeclared = {
    environment: null,
    needs: [],
    serviceIds: [],
    timeoutMinutes: null,
    uses: null,
  };
  const { container } = render(
    <WorkflowDiscoveryInventory
      report={inventoryReport({
        jobs: [
          { ...undeclared, jobId: "absent" },
          { ...undeclared, jobId: "dynamic", needs: null, serviceIds: null },
          {
            environment: "production",
            jobId: "static",
            needs: ["absent"],
            serviceIds: ["db"],
            timeoutMinutes: 10,
            uses: "./.github/workflows/reusable.yml",
          },
        ],
        unknownFields: ["job.environment.declared", "job.timeout_minutes", "job.uses"],
        unknownJobId: "dynamic",
      })}
    />,
  );

  const cells = (jobId: string) =>
    ["Environment", "Services", "Needs", "Workflow call", "Timeout"].map((label) =>
      factValue(container, jobId, label),
    );
  expect(cells("absent")).toEqual(["None", "None", "None", "None", "Not declared"]);
  expect(cells("dynamic")).toEqual(["Unknown", "Unknown", "Unknown", "Unknown", "Unknown"]);
  expect(cells("static")).toEqual([
    "production",
    "db",
    "absent",
    "./.github/workflows/reusable.yml",
    "10 min",
  ]);
});

test("blank declared names fall back to the workflow and job identity", () => {
  const report = inventoryReport({ jobs: [{ jobId: "build", name: " " }] });
  const { container } = render(
    <WorkflowDiscoveryInventory
      report={{ ...report, workflows: report.workflows.map((item) => ({ ...item, name: "" })) }}
    />,
  );

  const names = [...container.querySelectorAll(".discovery-primary-cell strong")];
  expect(names.map((item) => item.textContent)).toEqual(["Unnamed workflow", "build"]);
});

test.each([
  ["an undeclared group", { cancelInProgress: null, group: null }, "Not declared"],
  ["a dynamic group", null, "Unknown"],
  ["a group without a cancel rule", { cancelInProgress: null, group: "release" }, "release"],
  [
    "a group with a cancel rule",
    { cancelInProgress: false, group: "release" },
    "release; cancel: false",
  ],
])("workflow concurrency describes %s", (_, concurrency, expected) => {
  render(<WorkflowDiscoveryInventory report={inventoryReport({ concurrency })} />);

  const table = screen.getByRole("region", { name: "workflow summaries table" });
  const column = within(table)
    .getAllByRole("columnheader")
    .findIndex((header) => header.textContent === "Concurrency");
  expect(within(table).getAllByRole("cell")[column]?.textContent).toBe(expected);
});

test.each([
  ["another configuration is active", "0".repeat(64), false],
  ["the proposed configuration is active", undefined, true],
])("a proposal states its own effect when %s", (_, otherEpochId, isActive) => {
  const report = workflowDiscoveryFixture();
  const { admittedEpochId } = report.proposal;
  if (admittedEpochId === null) throw new Error("incomplete fixture");
  render(
    <WorkflowDiscoveryProposal
      authorityRevision={0}
      expectedActive={{ epochId: otherEpochId ?? admittedEpochId, revision: 7 }}
      onConfirmed={vi.fn()}
      onLockedChange={vi.fn()}
      onRefreshSnapshot={vi.fn()}
      report={report}
      scope={scope}
      session={undefined}
      snapshotLoading={false}
      snapshotReadRevision={0}
    />,
  );

  expect(screen.getByText(/passed existing policy admission/)).toHaveTextContent(
    "Discovery does not register or activate this proposal.",
  );
  const active = screen.queryByText(/active at revision 7/);
  if (isActive) expect(active).toBeVisible();
  else expect(active).toBeNull();
});

test("evidence rows name the workflow file and job of an otherwise equal record", () => {
  const report = workflowDiscoveryFixture();
  const [workflow] = report.workflows;
  const [templateJob] = workflow?.jobs ?? [];
  const [templateUnknown] = report.unknowns;
  const [templateFact] = report.facts;
  if (!workflow || !templateJob || !templateUnknown || !templateFact) {
    throw new Error("incomplete fixture");
  }
  const files = [".github/workflows/nightly.yml", ".github/workflows/release.yml"];
  const subjects = files.flatMap((path) => [
    { label: "Workflow", path, subjectId: `workflow:${path}` },
    { label: "deploy", path, subjectId: `job:${path}` },
  ]);
  const evidence = subjects.map(({ path, subjectId }) => ({
    field: "job.environment.declared",
    provenance: {
      ...templateUnknown.provenance,
      location: { column: 18, line: 7, path: "job.environment.declared" },
      workflowPath: path,
    },
    subjectId,
  }));
  render(
    <WorkflowDiscoveryEvidence
      report={{
        ...report,
        facts: evidence.map((item) => ({ ...templateFact, ...item, factId: item.subjectId })),
        unknowns: evidence.map((item) => ({
          ...templateUnknown,
          ...item,
          unknownId: item.subjectId,
        })),
        workflows: files.map((path) => ({
          ...workflow,
          jobs: [{ ...templateJob, jobId: "deploy", subjectId: `job:${path}` }],
          path,
          subjectId: `workflow:${path}`,
        })),
      }}
    />,
  );

  const expected = subjects.map(({ label, path }) => [label, `${path}:7:18`]);
  expect(subjectsAndSources("explicit unknowns table")).toEqual(expected);
  expect(subjectsAndSources("proven assertions table")).toEqual(expected);
});

function subjectsAndSources(name: string) {
  const table = screen.getByRole("region", { hidden: true, name });
  const headers = within(table)
    .getAllByRole("columnheader", { hidden: true })
    .map((header) => header.textContent);
  return within(table)
    .getAllByRole("row", { hidden: true })
    .slice(1)
    .map((row) => {
      const cells = within(row).getAllByRole("cell", { hidden: true });
      return ["Subject", "Source"].map((header) => cells[headers.indexOf(header)]?.textContent);
    });
}

function inventoryReport({
  concurrency = null,
  jobs = [{}],
  unknownFields = [],
  unknownJobId = "",
}: {
  readonly concurrency?: WorkflowItem["concurrency"];
  readonly jobs?: readonly Partial<JobItem>[];
  readonly unknownFields?: readonly string[];
  readonly unknownJobId?: string;
}): WorkflowDiscoveryReport {
  const report = workflowDiscoveryFixture();
  const [workflow] = report.workflows;
  const [templateJob] = workflow?.jobs ?? [];
  const [templateUnknown] = report.unknowns;
  if (!workflow || !templateJob || !templateUnknown) throw new Error("incomplete fixture");
  return {
    ...report,
    unknowns: unknownFields.map(
      (field): UnknownItem => ({
        ...templateUnknown,
        field,
        subjectId: `job:${unknownJobId}`,
        unknownId: `unknown:${field}`,
      }),
    ),
    workflows: [
      {
        ...workflow,
        concurrency,
        jobs: jobs.map((job) => ({ ...templateJob, ...job, subjectId: `job:${job.jobId}` })),
      },
    ],
  };
}

function factValue(container: HTMLElement, jobId: string, label: string) {
  const row = [...container.querySelectorAll("tr")].find((item) =>
    item.querySelector("td code")?.textContent?.endsWith(` / ${jobId}`),
  );
  const term = [...(row?.querySelectorAll("dt") ?? [])].find((item) => item.textContent === label);
  return term?.nextElementSibling?.textContent;
}
