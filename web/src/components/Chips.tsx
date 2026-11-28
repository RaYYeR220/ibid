import type { Decision, Footnote } from "../api";
import { actionLabel } from "../lib/decisions";
import { p2 } from "../lib/format";

const VERDICT = { supports: "supports", context: "context", contradicts: "the record differs" } as const;

export function VerdictChip({ f }: { f: Pick<Footnote, "verdict" | "p"> }) {
  return (
    <span className={`chip ${f.verdict}`}>
      {VERDICT[f.verdict]}
      {f.p != null && <span className="mono">p {p2(f.p)}</span>}
    </span>
  );
}

export function ActionChip({ action }: { action: Decision["action"] }) {
  return <span className={`chip a-${action ?? "skip"}`}>{actionLabel(action)}</span>;
}
