import { afterEach, describe, expect, test, vi } from "vitest";
import { proxyRequestIsAdmitted } from "../src/api/development/proxyPolicy";
import {
  approveGovernanceBaseline,
  fetchGovernanceBaseline,
  type GovernanceBaselineApprovalCommand,
} from "../src/api/governanceBaseline/client";
import { governanceBaselineReasonIsAdmitted } from "../src/api/governanceBaseline/reason";
import {
  type GovernanceBaselineApproval,
  type GovernanceBaselinePointer,
  governanceBaselineApprovalSchema,
} from "../src/api/governanceBaseline/schema";
import {
  governanceBaselineApprovalFixture,
  governanceBaselineReadFixture,
  governanceBaselineRecordFixture,
  governanceStateDigest,
  scopedGovernanceBaselineRecord,
} from "./governanceBaselineFixture";

const scope = { installationId: 1, repositoryId: 1 } as const;
const command: GovernanceBaselineApprovalCommand = {
  expectedActive: null,
  expectedStateDigest: "84e824c649cc36e3ec99cb36c0b37181e7b5fe6e0ed38e4b66bc5b016c821cb7",
  operationId: "00000000-0000-4000-8000-000000000000",
  reason: "Adopt repository governance",
  scope,
};

afterEach(() => vi.unstubAllGlobals());

describe("governance baseline client", () => {
  test.each([
    [governanceBaselineReadFixture(), "active"],
    [governanceBaselineReadFixture({ baseline: null, state: "absent" }), "absent"],
  ] as const)("admits an exact-scope %s read", async (body, state) => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => Response.json(body)),
    );

    await expect(fetchGovernanceBaseline(scope)).resolves.toMatchObject({
      kind: "ready",
      read: { state },
    });
  });

  test.each([
    "",
    " padded",
    "padded\u00a0",
    "\ufeffhidden",
    "hidden\u3000",
    "\u001ccontrol",
    "control\u0085",
    "nul\0byte",
    "\ud800",
  ])("rejects noncanonical reason %j before transport", async (reason) => {
    const transport = vi.fn();
    vi.stubGlobal("fetch", transport);

    expect(governanceBaselineReasonIsAdmitted(reason)).toBe(false);
    await expect(
      approveGovernanceBaseline({ ...command, reason }, "c".repeat(43)),
    ).resolves.toEqual({ kind: "invalid-response" });
    expect(transport).not.toHaveBeenCalled();
  });

  test.each(["\u00c4nderung genehmigt", "A\ufeffB", "exact reason"])(
    "admits bounded scalar reason %j",
    (reason) => {
      expect(governanceBaselineReasonIsAdmitted(reason)).toBe(true);
    },
  );

  test("binds an approval to same-origin credentials and the exact observation", async () => {
    const requests: Request[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (request: RequestInfo | URL) => {
        requests.push(request as Request);
        return Response.json(governanceBaselineApprovalFixture(), { status: 201 });
      }),
    );

    await expect(approveGovernanceBaseline(command, "c".repeat(43))).resolves.toMatchObject({
      kind: "complete",
      approval: { state: "accepted" },
    });
    const request = requests[0];
    expect(request?.credentials).toBe("same-origin");
    expect(request?.headers.get("x-csrf-token")).toBe("c".repeat(43));
    await expect(request?.clone().json()).resolves.toEqual({
      expectedActive: null,
      expectedStateDigest: command.expectedStateDigest,
      operationId: command.operationId,
      reason: command.reason,
    });
  });

  test.each([
    [401, "unauthenticated"],
    [403, "forbidden"],
    [409, "stale"],
    [409, "baseline_conflict"],
    [409, "operation_conflict"],
    [503, "overloaded"],
    [503, "unavailable"],
  ] as const)("maps HTTP %s to exact %s failure", async (status, error) => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => Response.json({ error, ok: false }, { status })),
    );

    await expect(approveGovernanceBaseline(command, "c".repeat(43))).resolves.toEqual({
      kind: error,
    });
  });

  test.each([
    [
      "scope substitution",
      governanceBaselineReadFixture({ scope: { installationId: 1, repositoryId: 2 } }),
    ],
    [
      "state digest substitution",
      governanceBaselineReadFixture({
        baseline: governanceBaselineRecordFixture({
          state: {
            ...governanceBaselineRecordFixture().state,
            stateDigest: "f".repeat(64),
          },
          pointer: {
            ...governanceBaselineRecordFixture().pointer,
            stateDigest: "f".repeat(64),
          },
        }),
      }),
    ],
    [
      "non-adjacent predecessor",
      governanceBaselineReadFixture({
        baseline: governanceBaselineRecordFixture({
          pointer: { ...governanceBaselineRecordFixture().pointer, version: 3 },
          supersedes: {
            baselineId: `governance-baseline:${"c".repeat(64)}`,
            stateDigest: command.expectedStateDigest,
            version: 1,
          },
        }),
      }),
    ],
  ])("rejects %s in a retained read", async (_label, body) => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => Response.json(body)),
    );

    await expect(fetchGovernanceBaseline(scope)).resolves.toEqual({ kind: "invalid-response" });
  });

  test("rejects a duplicate retained under another operation", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        Response.json(
          governanceBaselineApprovalFixture({
            baseline: governanceBaselineRecordFixture({
              operationId: "11111111-1111-4111-8111-111111111111",
            }),
            state: "duplicate",
          }),
          { status: 200 },
        ),
      ),
    );

    await expect(approveGovernanceBaseline(command, "c".repeat(43))).resolves.toEqual({
      kind: "invalid-response",
    });
  });
});

describe("governance baseline approval binding", () => {
  const record = governanceBaselineRecordFixture();
  const otherOperation = "22222222-2222-4222-8222-222222222222";
  const otherState = {
    ...record.state,
    repository: { ...record.state.repository, defaultBranch: "main" },
  };
  const active: GovernanceBaselinePointer = {
    baselineId: `governance-baseline:${"c".repeat(64)}`,
    stateDigest: "d".repeat(64),
    version: 1,
  };
  const successor = governanceBaselineRecordFixture({
    pointer: { ...record.pointer, version: 2 },
    supersedes: active,
  });

  async function receive(
    approval: GovernanceBaselineApproval,
    status: number,
    expectedActive: GovernanceBaselinePointer | null,
  ) {
    expect(governanceBaselineApprovalSchema.safeParse(approval).success).toBe(true);
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => Response.json(approval, { status })),
    );
    return approveGovernanceBaseline({ ...command, expectedActive }, "c".repeat(43));
  }

  test.each([
    ["first baseline", {}, 201, null],
    ["duplicate request", { state: "duplicate" }, 200, null],
    ["successor", { baseline: successor }, 201, active],
    [
      "unchanged baseline from an earlier operation",
      { requestOperationId: command.operationId, state: "unchanged" },
      200,
      record.pointer,
    ],
  ] as const)("admits the exact %s", async (_name, changes, status, expectedActive) => {
    const approval = governanceBaselineApprovalFixture(changes);
    await expect(receive(approval, status, expectedActive)).resolves.toEqual({
      approval,
      kind: "complete",
    });
  });

  test.each([
    ["installation", { installationId: 2, repositoryId: 1 }],
    ["repository", { installationId: 1, repositoryId: 2 }],
  ] as const)("rejects a coherent read and approval of another %s", async (_name, foreign) => {
    const baseline = await scopedGovernanceBaselineRecord(foreign);
    const read = governanceBaselineReadFixture({ baseline, scope: foreign });
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => Response.json(read)),
    );
    await expect(fetchGovernanceBaseline(foreign)).resolves.toEqual({ kind: "ready", read });
    await expect(fetchGovernanceBaseline(scope)).resolves.toEqual({ kind: "invalid-response" });

    const approval = governanceBaselineApprovalFixture({ baseline, scope: foreign });
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => Response.json(approval, { status: 201 })),
    );
    const reviewed = { ...command, expectedStateDigest: baseline.pointer.stateDigest };
    await expect(
      approveGovernanceBaseline({ ...reviewed, scope: foreign }, "c".repeat(43)),
    ).resolves.toEqual({ approval, kind: "complete" });
    await expect(approveGovernanceBaseline(reviewed, "c".repeat(43))).resolves.toEqual({
      kind: "invalid-response",
    });
  });

  test("rejects a coherent approval of another operation", async () => {
    const approval = governanceBaselineApprovalFixture({
      baseline: governanceBaselineRecordFixture({ operationId: otherOperation }),
      requestOperationId: otherOperation,
    });
    await expect(receive(approval, 201, null)).resolves.toEqual({ kind: "invalid-response" });
  });

  test("rejects a coherent approval of another governance state", async () => {
    const stateDigest = await governanceStateDigest(otherState);
    const approval = governanceBaselineApprovalFixture({
      baseline: governanceBaselineRecordFixture({
        pointer: { ...record.pointer, stateDigest },
        state: { ...otherState, stateDigest },
      }),
    });
    await expect(receive(approval, 201, null)).resolves.toEqual({ kind: "invalid-response" });
  });

  test("rejects a retained state that is not the preimage of its digest", async () => {
    const approval = governanceBaselineApprovalFixture({
      baseline: governanceBaselineRecordFixture({ state: otherState }),
    });
    await expect(receive(approval, 201, null)).resolves.toEqual({ kind: "invalid-response" });
  });

  test.each([
    ["accepted", 200],
    ["duplicate", 201],
  ] as const)("rejects an exact %s outcome with HTTP %s", async (state, status) => {
    const approval = governanceBaselineApprovalFixture({ state });
    await expect(receive(approval, status, null)).resolves.toEqual({ kind: "invalid-response" });
  });

  test.each([
    ["a successor when no baseline was expected", { baseline: successor }, 201, null],
    ["a first baseline when a predecessor was expected", {}, 201, active],
    [
      "a successor of another predecessor",
      { baseline: successor },
      201,
      { ...active, baselineId: `governance-baseline:${"e".repeat(64)}` },
    ],
    ["an unchanged outcome without an expected baseline", { state: "unchanged" }, 200, null],
    [
      "an unchanged outcome for another active pointer",
      { state: "unchanged" },
      200,
      { ...record.pointer, version: 2 },
    ],
  ] as const)("rejects %s", async (_name, changes, status, expectedActive) => {
    const approval = governanceBaselineApprovalFixture(changes);
    await expect(receive(approval, status, expectedActive)).resolves.toEqual({
      kind: "invalid-response",
    });
  });
});

describe("governance baseline development proxy", () => {
  const path = "/api/v1/workbench/repositories/1/1/governance-baselines";

  test.each([
    ["GET", path, true],
    ["POST", path, true],
    ["DELETE", path, false],
    ["GET", `${path}?unknown=1`, false],
  ] as const)("admits only the exact browser baseline route", (method, url, expected) => {
    expect(proxyRequestIsAdmitted(method, url)).toBe(expected);
  });
});
