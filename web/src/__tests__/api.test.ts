import { describe, expect, it, vi } from "vitest";
import {
  ApiError,
  ApiParseError,
  SESSION_TOKEN_KEY,
  buildPrivateSessionLink,
  createApiClient,
  initSessionToken,
  parseApproveResponse,
  parseDiff,
  parseFinishResponse,
  parseOptions,
  parseRequestChangesResponse,
  parseSetup,
  parseStartResponse,
  parseWatchSnapshot,
  type TokenEnvironment,
} from "../api";
import {
  makeDiffFixture,
  makeMissionFixture,
  makeOptionsFixture,
  makeSetupFixture,
} from "./fixtures";

function createMemoryStorage(initial: Record<string, string> = {}) {
  const map = new Map<string, string>(Object.entries(initial));
  return {
    getItem: vi.fn((key: string) => (map.has(key) ? (map.get(key) ?? null) : null)),
    setItem: vi.fn((key: string, value: string) => {
      map.set(key, value);
    }),
    removeItem: vi.fn((key: string) => {
      map.delete(key);
    }),
    dump: () => Object.fromEntries(map.entries()),
  };
}

describe("token handling", () => {
  it("reads non-empty hash token, stores it in sessionStorage, and removes hash from URL", () => {
    const storage = createMemoryStorage();
    const replaceState = vi.fn();
    const env: TokenEnvironment = {
      location: {
        hash: "#secret-token-xyz",
        pathname: "/",
        search: "?view=tasks",
        origin: "http://127.0.0.1:43210",
      },
      history: { replaceState },
      sessionStorage: storage,
    };

    const token = initSessionToken(env);
    expect(token).toBe("secret-token-xyz");
    expect(storage.setItem).toHaveBeenCalledWith(SESSION_TOKEN_KEY, "secret-token-xyz");
    expect(replaceState).toHaveBeenCalledWith(null, "", "/?view=tasks");
  });

  it("never stores 'null' when both hash and sessionStorage are empty", () => {
    const storage = createMemoryStorage();
    const replaceState = vi.fn();
    const env: TokenEnvironment = {
      location: { hash: "", pathname: "/", search: "", origin: "http://127.0.0.1:43210" },
      history: { replaceState },
      sessionStorage: storage,
    };

    const token = initSessionToken(env);
    expect(token).toBeNull();
    expect(storage.setItem).not.toHaveBeenCalled();
    expect(storage.dump()).toEqual({});
  });

  it("clears literal 'null' values if previously polluted in sessionStorage", () => {
    const storage = createMemoryStorage({
      [SESSION_TOKEN_KEY]: "null",
      session: "null",
    });
    const env: TokenEnvironment = {
      location: { hash: "#   ", pathname: "/", search: "", origin: "http://127.0.0.1:43210" },
      history: { replaceState: vi.fn() },
      sessionStorage: storage,
    };

    expect(initSessionToken(env)).toBeNull();
    expect(storage.setItem).not.toHaveBeenCalled();
    expect(storage.dump()).toEqual({});
  });

  it("builds private session link with origin, path, and hash token", () => {
    expect(
      buildPrivateSessionLink("abc123", {
        origin: "http://127.0.0.1:5000",
        pathname: "/",
      }),
    ).toBe("http://127.0.0.1:5000/#abc123");
  });
});

describe("boundary parsing", () => {
  it("parses valid setup, options, watch variants, diff, and action responses", () => {
    const setup = parseSetup(makeSetupFixture());
    expect(setup.project).toBe("agent-swarm");
    expect(setup.default_budget).toEqual({
      max_spawns: 20,
      max_usd: 25,
      max_tokens: 40_000_000,
      max_waves: 4,
      wall_timeout_s: 1800,
    });
    expect(setup.default_allowed_prefixes).toEqual(["src/", "tests/"]);
    expect(setup.leads).toHaveLength(4);

    // Omitting default_allowed_prefixes defaults safely to []
    const setupWithoutPrefixes = parseSetup({
      ...makeSetupFixture(),
      default_allowed_prefixes: undefined,
    });
    expect(setupWithoutPrefixes.default_allowed_prefixes).toEqual([]);

    const options = parseOptions(makeOptionsFixture());
    expect(options[0]?.can_write).toBe(false);
    expect(options[1]?.can_write).toBe(true);

    expect(parseWatchSnapshot({ history: [] })).toEqual({ kind: "empty", history: [] });

    const waiting = parseWatchSnapshot({
      mode: "waiting",
      requested_mission: "m-404",
      history: ["m-1"],
    });
    expect(waiting).toEqual({
      kind: "waiting",
      requested_mission: "m-404",
      reason: "",
      history: ["m-1"],
    });

    const fixture = makeMissionFixture();
    const rawMission = {
      ...fixture,
      gates: fixture.gates.map((g) => [g.id, g.status]),
    };
    const parsedMission = parseWatchSnapshot(rawMission);
    expect(parsedMission.kind).toBe("mission");
    if (parsedMission.kind === "mission") {
      expect(parsedMission.tasks).toHaveLength(3);
      expect(parsedMission.kpis.spend.cost_complete).toBe(false);
      expect(parsedMission.gates[0]).toEqual({ id: "G1", status: "BLOCK" });
    }

    const diff = parseDiff(
      makeDiffFixture({
        files: [
          {
            ...makeDiffFixture().files[0]!,
            mode_change: "100644 -> 100755",
          },
        ],
      }),
    );
    expect(diff.files[0]?.mode_change).toBe("100644 -> 100755");
    expect(diff.files[0]?.hunks[0]?.lines).toHaveLength(4);

    // Superseded claim replay state is accepted
    const supersededMission = {
      ...rawMission,
      tasks: [
        {
          ...fixture.tasks[0]!,
          claims: [
            {
              id: "c-old",
              summary: "Retired by revision",
              verdict: "VERIFIED",
              replay: "superseded",
              command: "pytest -q",
            },
          ],
        },
      ],
    };
    const parsedSuperseded = parseWatchSnapshot(supersededMission);
    expect(parsedSuperseded.kind).toBe("mission");
    if (parsedSuperseded.kind === "mission") {
      expect(parsedSuperseded.tasks[0]?.claims[0]?.replay).toBe("superseded");
    }

    expect(parseStartResponse({ mission: "m-1", errors: [] })).toEqual({
      mission: "m-1",
      errors: [],
    });
    expect(
      parseApproveResponse({
        ok: true,
        merged_sha: "abc1234",
        verified: ["c1"],
        skipped_claims: ["c2"],
        resolved: ["coder-1"],
      }),
    ).toMatchObject({ ok: true, merged_sha: "abc1234" });
    expect(parseRequestChangesResponse({ ok: true, role: "coder-1-r2" })).toEqual({
      ok: true,
      role: "coder-1-r2",
    });
    expect(parseFinishResponse({ ok: true, gates: { G1: { passed: true } }, result: {} }).ok).toBe(
      true,
    );
  });

  it("rejects malformed data with ApiParseError", () => {
    expect(() => parseSetup(null)).toThrow(ApiParseError);
    expect(() =>
      parseSetup({
        ...makeSetupFixture(),
        default_budget: undefined,
      }),
    ).toThrow(ApiParseError);
    expect(() =>
      parseSetup({
        ...makeSetupFixture(),
        leads: [{ ...makeSetupFixture().leads[0], harness: "unknown-cli" }],
      }),
    ).toThrow(ApiParseError);

    expect(() => parseOptions({ not: "an-array" })).toThrow(ApiParseError);
    expect(() =>
      parseOptions([{ ...makeOptionsFixture()[0], can_write: "yes" }]),
    ).toThrow(ApiParseError);

    // Invalid task lane
    const badMission = {
      ...makeMissionFixture(),
      gates: [["G1", "ok"]],
      tasks: [{ ...makeMissionFixture().tasks[0], lane: "invalid_lane" }],
    };
    expect(() => parseWatchSnapshot(badMission)).toThrow(ApiParseError);

    // Missing kpis on active mission
    const noKpis = {
      ...makeMissionFixture(),
      gates: [["G1", "ok"]],
      kpis: undefined,
    };
    expect(() => parseWatchSnapshot(noKpis)).toThrow(ApiParseError);

    // Non-finite number
    const badSeconds = {
      ...makeMissionFixture(),
      gates: [["G1", "ok"]],
      seconds: Number.NaN,
    };
    expect(() => parseWatchSnapshot(badSeconds)).toThrow(ApiParseError);

    // Bad diff status & mode_change
    expect(() =>
      parseDiff({
        ...makeDiffFixture(),
        files: [{ ...makeDiffFixture().files[0], status: "copied" }],
      }),
    ).toThrow(ApiParseError);
    expect(() =>
      parseDiff({
        ...makeDiffFixture(),
        files: [{ ...makeDiffFixture().files[0], mode_change: 755 }],
      }),
    ).toThrow(ApiParseError);
  });

  it("parses structured ApiError payloads on failed responses", async () => {
    const fetchMock = vi.fn<typeof fetch>(async () =>
      new Response(
        JSON.stringify({
          error: "Replay failed for 1 claim.",
          failed_claims: [{ id: "c-auth", reason: "exit 1 on head" }],
          conflicts: ["src/auth.py"],
        }),
        { status: 422, headers: { "Content-Type": "application/json" } },
      ),
    );

    const client = createApiClient("tok-1", fetchMock);
    await expect(
      client.approveWorker({
        mission: "m-1",
        role: "coder-1",
        launch: "l-1",
        head_sha: "abc",
        target_branch: "main",
        claim_commands: { "c-auth": "pytest -q" },
      }),
    ).rejects.toSatisfy((err: unknown) => {
      return (
        err instanceof ApiError &&
        err.status === 422 &&
        err.failedClaims.length === 1 &&
        err.failedClaims[0]?.id === "c-auth" &&
        err.conflicts[0] === "src/auth.py"
      );
    });

    const [, init] = fetchMock.mock.calls[0] ?? [];
    expect((init?.headers as Record<string, string>)["Authorization"]).toBe("Bearer tok-1");
  });

  it("parses ignored_files, blockers, and outside_paths on ApiError and sends allowed_prefixes only when requested", async () => {
    const twelveIgnored = Array.from({ length: 12 }, (_, i) => `tmp/ignored-${i + 1}.log`);
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            error: "Ignored files block replay (showing first 10).",
            ignored_files: twelveIgnored,
          }),
          { status: 409, headers: { "Content-Type": "application/json" } },
        ),
      )
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            error: "Finish gates failed.",
            blockers: ["G3 integrity failed: 2 files changed outside allowed paths."],
            outside_paths: ["docs/notes.md", "scripts/check.sh"],
            gates: { G3: { passed: false } },
          }),
          { status: 422, headers: { "Content-Type": "application/json" } },
        ),
      )
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({ ok: true, gates: { G3: { passed: true } }, result: {} }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        ),
      );

    const client = createApiClient("tok-2", fetchMock);

    await expect(
      client.approveWorker({
        mission: "m-1",
        role: "coder-1",
        launch: "l-1",
        head_sha: "abc",
        target_branch: "main",
        claim_commands: {},
      }),
    ).rejects.toSatisfy(
      (err: unknown) =>
        err instanceof ApiError &&
        err.status === 409 &&
        err.ignoredFiles.length === 12 &&
        err.ignoredFiles[11] === "tmp/ignored-12.log",
    );

    await expect(client.finishMission("m-1")).rejects.toSatisfy(
      (err: unknown) =>
        err instanceof ApiError &&
        err.status === 422 &&
        err.blockers[0] === "G3 integrity failed: 2 files changed outside allowed paths." &&
        err.outsidePaths.join(",") === "docs/notes.md,scripts/check.sh",
    );

    expect(JSON.parse(String(fetchMock.mock.calls[1]?.[1]?.body))).toEqual({ mission: "m-1" });

    await client.finishMission("m-1", ["docs/notes.md", "scripts/check.sh"]);
    expect(JSON.parse(String(fetchMock.mock.calls[2]?.[1]?.body))).toEqual({
      mission: "m-1",
      allowed_prefixes: ["docs/notes.md", "scripts/check.sh"],
    });
  });
});
