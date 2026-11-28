// Sentence and token helpers, the same rules the chapter writer uses to place footnote markers.

const WORD = /[\p{L}\p{N}][\p{L}\p{N}'’]*/gu;

export function tokens(text: string): string[] {
  return (text.toLowerCase().match(WORD) ?? []).map((t) => t.replace(/['’]s$/, ""));
}

/** Words of four or more letters, or anything with a digit. */
export function contentTokens(text: string): Set<string> {
  return new Set(tokens(text).filter((t) => t.length >= 4 || /\d/.test(t)));
}

export function words(text: string): number {
  return (text.match(WORD) ?? []).length;
}

/** [start, end) spans of sentences; the last one runs to the end of the text. */
export function sentenceSpans(text: string): [number, number][] {
  const spans: [number, number][] = [];
  const re = /[.!?…]+["'”’)]*(?=\s|$)/g;
  let start = 0;
  for (let m = re.exec(text); m; m = re.exec(text)) {
    const end = m.index + m[0].length;
    spans.push([start, end]);
    start = end;
  }
  const last = text.trimEnd().length;
  if (start < last) spans.push([start, last]);
  return spans;
}

export function overlap(a: Set<string>, b: Set<string>): number {
  let n = 0;
  a.forEach((t) => {
    if (b.has(t)) n += 1;
  });
  return n;
}

export function firstSentence(text: string, max = 64): string {
  const [s] = sentenceSpans(text);
  const one = (s ? text.slice(s[0], s[1]) : text).trim();
  if (one.length <= max) return one;
  const cut = one.slice(0, max);
  return cut.slice(0, Math.max(cut.lastIndexOf(" "), max - 12)).replace(/[,;:\s]+$/, "") + "…";
}
