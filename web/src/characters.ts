import artAgy from "./art/art-agy.png";
import artClaude from "./art/art-claude.png";
import artCodex from "./art/art-codex.png";
import artLead from "./art/art-lead.png";
import artPi from "./art/art-pi.png";
import charactersJson from "./art/characters.json";
import type { LeadState, TaskRow } from "./types";

export type CharacterHarness = "claude" | "codex" | "agy" | "pi" | "lead";
export type CharacterPose = "idle" | "working" | "done" | "failed";

export interface CharacterProfile {
  readonly id: string;
  readonly name: string;
  readonly personality: string;
  readonly lines: Readonly<Record<CharacterPose, string>>;
}

export interface AssignedCharacter {
  readonly harness: CharacterHarness | null;
  readonly sheetUrl: string | null;
  readonly column: number;
  readonly profile: CharacterProfile | null;
  readonly initial: string;
}

const SHEET_BY_HARNESS: Readonly<Record<CharacterHarness, string>> = {
  claude: artClaude,
  codex: artCodex,
  agy: artAgy,
  pi: artPi,
  lead: artLead,
};

const CATALOG = charactersJson as Readonly<Record<CharacterHarness, readonly CharacterProfile[]>>;

export const POSE_ROW: Readonly<Record<CharacterPose, number>> = {
  idle: 0,
  working: 1,
  done: 2,
  failed: 3,
};

export function normalizeCharacterHarness(
  harness: string | null | undefined,
  kind?: "worker" | "lead" | "checklist",
): CharacterHarness | null {
  if (kind === "lead") {
    return "lead";
  }
  const value = (harness ?? "").trim().toLowerCase();
  if (value === "claude" || value === "codex" || value === "agy" || value === "pi" || value === "lead") {
    return value;
  }
  return null;
}

export function poseForState(
  state: string,
  options?: {
    readonly running?: boolean;
    readonly approved?: boolean;
    readonly verdict?: string;
  },
): CharacterPose {
  const s = state.trim().toLowerCase();
  const v = (options?.verdict ?? "").trim().toLowerCase();
  if (options?.running === true || s === "running") {
    return "working";
  }
  if (s === "failed" || s === "reaped" || s === "blocked" || v === "blocked") {
    return "failed";
  }
  if (s === "issues" || v === "issues") {
    return "idle";
  }
  if (s === "passed" || v === "pass") {
    return "done";
  }
  if ((s === "approved" || options?.approved === true) && v === "") {
    return "done";
  }
  return "idle";
}

export function baseRoleName(role: string): string {
  const match = role.match(/^(.+)-r\d+$/);
  return match?.[1] ?? role;
}

function hashOffset(key: string): number {
  let hash = 2166136261;
  for (let i = 0; i < key.length; i += 1) {
    hash ^= key.charCodeAt(i);
    hash = Math.imul(hash, 16777619);
  }
  return (hash >>> 0) % 6;
}

function compareLaunchOrder(a: TaskRow, b: TaskRow): number {
  const aStart = a.first_began_s ?? a.work_began_s ?? Number.POSITIVE_INFINITY;
  const bStart = b.first_began_s ?? b.work_began_s ?? Number.POSITIVE_INFINITY;
  if (aStart !== bStart) {
    return aStart - bStart;
  }
  const aLaunch = a.launch ?? "";
  const bLaunch = b.launch ?? "";
  if (aLaunch !== bLaunch) {
    return aLaunch.localeCompare(bLaunch);
  }
  return (a.role ?? a.id).localeCompare(b.role ?? b.id);
}

export function assignMissionCharacters(
  missionId: string,
  tasks: readonly TaskRow[],
  lead: LeadState | null = null,
): ReadonlyMap<string, AssignedCharacter> {
  const result = new Map<string, AssignedCharacter>();
  const byHarness = new Map<CharacterHarness, TaskRow[]>();

  for (const task of tasks) {
    if (task.kind === "checklist") {
      continue;
    }
    const role = task.role ?? task.id;
    const harness = normalizeCharacterHarness(task.harness, task.kind);
    if (!harness) {
      result.set(role, {
        harness: null,
        sheetUrl: null,
        column: 0,
        profile: null,
        initial: role.slice(0, 1).toUpperCase() || "?",
      });
      continue;
    }
    const list = byHarness.get(harness) ?? [];
    list.push(task);
    byHarness.set(harness, list);
  }

  for (const [harness, group] of byHarness.entries()) {
    const sorted = [...group].sort(compareLaunchOrder);
    const offset = hashOffset(`${missionId}:${harness}`);
    const baseToCol = new Map<string, number>();
    let nextIdx = 0;

    for (const task of sorted) {
      const role = task.role ?? task.id;
      const base = baseRoleName(role);
      let col = baseToCol.get(base);
      if (col === undefined) {
        col = (offset + nextIdx) % 6;
        nextIdx += 1;
        baseToCol.set(base, col);
      }
      const profile = CATALOG[harness][col] ?? null;
      result.set(role, {
        harness,
        sheetUrl: SHEET_BY_HARNESS[harness],
        column: col,
        profile,
        initial: role.slice(0, 1).toUpperCase() || "?",
      });
    }
  }

  if (lead && !result.has("lead")) {
    const col = hashOffset(`${missionId}:lead`);
    const profile = CATALOG.lead[col] ?? null;
    result.set("lead", {
      harness: "lead",
      sheetUrl: SHEET_BY_HARNESS.lead,
      column: col,
      profile,
      initial: "L",
    });
  }

  return result;
}

export function fallbackCharacter(
  missionId: string,
  role: string,
  harness: string,
  kind: "worker" | "lead",
): AssignedCharacter {
  const normalized = normalizeCharacterHarness(harness, kind);
  if (!normalized) {
    return {
      harness: null,
      sheetUrl: null,
      column: 0,
      profile: null,
      initial: role.slice(0, 1).toUpperCase() || "?",
    };
  }
  const col = hashOffset(`${missionId}:${normalized}:${baseRoleName(role)}`);
  const profile = CATALOG[normalized][col] ?? null;
  return {
    harness: normalized,
    sheetUrl: SHEET_BY_HARNESS[normalized],
    column: col,
    profile,
    initial: role.slice(0, 1).toUpperCase() || "?",
  };
}
