import { api, type Decision, type Review, type Story, type StoryRow } from "../api";
import { callDay } from "../lib/format";
import { firstSentence, words } from "../lib/text";
import { retellTarget } from "../lib/decisions";
import { T } from "../lib/config";

export type FieldTelling = { who: string; when: string; words: number };

export type FieldStory = {
  key: string;
  storyId: number | null;
  title: string;
  tellings: FieldTelling[];
  guest: boolean;
  twoVersions: boolean;
  footnotes: number;
};

export type Arrival = {
  who: string;
  when: string;
  quote: string | null;
  target: string;
  p: number;
  merge: boolean;
  /** merge only: the target's last telling is the one arriving */
  words: number;
  /** ask only: the line the family ticks in review.md */
  prompt: string | null;
};

export type FieldModel = {
  source: "live" | "sample";
  stories: FieldStory[];
  arrivals: Arrival[];
  narrators: string[];
  hasGuests: boolean;
};

const MAX_STORIES = 10;
const MAX_GUEST = 3;

function toField(row: StoryRow, detail: Story | null, guest: boolean): FieldStory {
  const tellings: FieldTelling[] = detail
    ? detail.tellings.map((t) => ({ who: t.narrator, when: callDay(t.call_date), words: Math.max(3, words(t.text)) }))
    : Array.from({ length: Math.max(1, row.tellings) }, (_, i) => ({
        who: row.narrators[i % Math.max(1, row.narrators.length)] ?? "Guest",
        when: callDay(row.last_told),
        words: 30,
      }));
  return {
    key: `s${row.id}`,
    storyId: row.id,
    title: row.title,
    tellings,
    guest,
    twoVersions: !!detail && detail.disagreements.length > 0,
    footnotes: row.footnotes,
  };
}

/** The title inside the review prompt: Is this the same story as "The '55 flood"? (p=0.62) */
function promptTitle(prompt: string): string | null {
  const m = /"(.+)"/.exec(prompt) ?? /'(.+)'/.exec(prompt);
  return m ? m[1] : null;
}

export async function loadField(signal: AbortSignal): Promise<FieldModel | null> {
  const [rows, guestRows, reviews, decisions] = await Promise.all([
    api.stories("hallorans", signal).catch(() => [] as StoryRow[]),
    api.stories("guestbook", signal).catch(() => [] as StoryRow[]),
    api.reviews("hallorans", signal).catch(() => [] as Review[]),
    api.decisions("hallorans", 200, signal).catch(() => [] as Decision[]),
  ]);
  const guests = guestRows.slice(-MAX_GUEST);
  const pick = [...rows.map((r) => ({ r, guest: false })), ...guests.map((r) => ({ r, guest: true }))];
  if (!pick.length) return null;
  const details = await Promise.all(pick.map(({ r }) => api.story(r.id, signal).catch(() => null)));
  const byId = new Map<number, Story>();
  details.forEach((d) => d && byId.set(d.id, d));

  // The ask: an open "same story?" question the family has not answered yet.
  const review = reviews.find((r) => r.p != null && r.p >= T.retellAsk && r.p < T.retellAuto && promptTitle(r.prompt));
  const askTarget = review ? (details.find((d) => d && d.title === promptTitle(review.prompt)) ?? null) : null;

  // The merge: the latest retelling Jev was sure about, preferring the story the open question is about.
  const arrivals: Arrival[] = [];
  const merges = decisions
    .filter((d) => d.action === "auto" && retellTarget(d.kind) !== null && (d.p ?? 0) >= T.retellAuto)
    .filter((d) => (byId.get(retellTarget(d.kind)!)?.tellings.length ?? 0) > 1)
    .sort((a, b) => (b.created_at ?? "").localeCompare(a.created_at ?? "") || b.id - a.id);
  const merge = merges.find((d) => retellTarget(d.kind) === askTarget?.id) ?? merges[0];
  if (merge) {
    const target = byId.get(retellTarget(merge.kind)!)!;
    const last = target.tellings[target.tellings.length - 1];
    if (target.tellings.length > 1) {
      arrivals.push({
        who: last.narrator,
        when: callDay(last.call_date),
        quote: firstSentence(last.text, 52),
        target: `s${target.id}`,
        p: merge.p ?? 0,
        merge: true,
        words: Math.max(3, words(last.text)),
        prompt: null,
      });
    }
  }

  let pendingStory: number | null = null;
  if (review) {
    const target = askTarget;
    if (target) {
      // the telling under review: a story of its own that carries the 'ask' decision about this target
      const pending = details.find(
        (d) =>
          d &&
          d.id !== target.id &&
          d.decisions.some((x) => x.action === "ask" && retellTarget(x.kind) === target.id && x.p === review.p),
      );
      const t = pending?.tellings[pending.tellings.length - 1];
      if (pending) pendingStory = pending.id;
      arrivals.push({
        who: t?.narrator ?? "",
        when: t ? callDay(t.call_date) : "",
        quote: t ? firstSentence(t.text, 46) : null,
        target: `s${target.id}`,
        p: review.p ?? 0,
        merge: false,
        words: 0,
        prompt: review.prompt,
      });
    }
  }

  let stories = pick
    .filter(({ r }) => r.id !== pendingStory)
    .map(({ r, guest }) => toField(r, byId.get(r.id) ?? null, guest));
  // Keep the arrival targets and the biggest stories when there are more than the field has room for.
  const targets = new Set(arrivals.map((a) => a.target));
  const size = (s: FieldStory) => s.tellings.reduce((n, t) => n + t.words, 0);
  const guestKeep = stories.filter((s) => s.guest).slice(-MAX_GUEST);
  const family = stories.filter((s) => !s.guest).sort((a, b) => Number(targets.has(b.key)) - Number(targets.has(a.key)) || size(b) - size(a));
  stories = [...family.slice(0, MAX_STORIES - guestKeep.length), ...guestKeep];

  const narrators = [...new Set(stories.filter((s) => !s.guest).flatMap((s) => s.tellings.map((t) => t.who)))];
  return { source: "live", stories, arrivals, narrators, hasGuests: guestKeep.length > 0 };
}

/** Shown only when the archive cannot be read: the fictional Halloran seed list, labelled as a sample. */
export function sampleField(): FieldModel {
  const t = (who: string, when: string, w = 40): FieldTelling => ({ who, when, words: w });
  const s = (key: string, title: string, tellings: FieldTelling[], twoVersions = false): FieldStory => ({
    key,
    storyId: null,
    title,
    tellings,
    guest: false,
    twoVersions,
    footnotes: 0,
  });
  return {
    source: "sample",
    stories: [
      s("flood", "The '55 flood", [t("Walt", "Sun 8 Nov", 62), t("Gene", "Sun 15 Nov", 44), t("Walt", "Sun 22 Nov", 30)], true),
      s("thanks", "Thanksgiving '71", [t("Walt", "Sun 15 Nov"), t("June", "Sun 22 Nov")], true),
      s("catfish", "The Delaware catfish", [t("Walt", "Sun 1 Nov"), t("Walt", "Sun 15 Nov")]),
      s("met", "How we met", [t("Walt", "Sun 8 Nov"), t("June", "Sun 8 Nov", 44)], true),
      s("gas", "First licence, gas at 29¢", [t("Walt", "Sun 1 Nov", 34)]),
      s("dress", "The yellow dress", [t("June", "Sun 8 Nov", 30)]),
      s("pies", "Wednesday pies", [t("June", "Sun 22 Nov", 28)]),
    ],
    arrivals: [
      { who: "Walt", when: "Sun 22 Nov", quote: "“Mom tied a dish towel around my wrist…”", target: "flood", p: 0.91, merge: true, words: 30, prompt: null },
      {
        who: "Walt",
        when: "Sun 22 Nov",
        quote: "“No school bus for a month after.”",
        target: "flood",
        p: 0.62,
        merge: false,
        words: 0,
        prompt: "Is this the same story as \"The '55 flood\"? (p=0.62)",
      },
    ],
    narrators: ["Walt", "June", "Gene"],
    hasGuests: false,
  };
}
