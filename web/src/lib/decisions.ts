import type { Decision } from "../api";

/** What a Jev question was about, from its name (retell_s12, two_versions_0, verdict_e1, route, ...). */
export function kindLabel(kind: string): string {
  if (kind.startsWith("retell_s")) return "Same story?";
  if (kind.startsWith("two_versions")) return "Two versions?";
  if (kind.startsWith("verdict_")) return "Footnote verdict";
  const fixed: Record<string, string> = {
    route: "Where to look it up",
    privacy: "Hold for privacy?",
    next_question: "Next question",
    wrap_up: "Ready to end?",
    confirm_identity: "Right person?",
    wrong_number: "Wrong number?",
  };
  return fixed[kind] ?? kind.replace(/_/g, " ");
}

export function actionLabel(action: Decision["action"]): string {
  switch (action) {
    case "auto":
      return "acted";
    case "ask":
      return "asked the family";
    case "hold":
      return "held";
    case "skip":
      return "passed";
    default:
      return "recorded";
  }
}

/** The story a retell question compared against (retell_s12 -> 12). */
export function retellTarget(kind: string): number | null {
  const m = /^retell_s(\d+)$/.exec(kind);
  return m ? Number(m[1]) : null;
}
