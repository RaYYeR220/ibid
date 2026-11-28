// Narrator tints: the field colours each sentence by who told it.
const NAMED: Record<string, string> = {
  walt: "#b9b0cd",
  june: "#dba6ba",
  gene: "#91a6cc",
  guest: "#9fc0ad",
};
const SPARE = ["#cdb894", "#9bbccc", "#c3a6d8", "#b8c48f", "#d3a48f", "#a3aee0"];

export function tint(name: string): string {
  const key = name.trim().toLowerCase();
  if (NAMED[key]) return NAMED[key];
  let h = 0;
  for (const ch of key) h = (h * 31 + ch.charCodeAt(0)) >>> 0;
  return SPARE[h % SPARE.length];
}
