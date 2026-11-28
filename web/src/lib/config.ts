// Public links and the product's default thresholds (src/ibid/config.py, Thresholds).
export const GITHUB_URL = "https://github.com/RaYYeR220/ibid";
export const DOCS_URL = `${GITHUB_URL}#readme`;
export const EVALS_URL = `${GITHUB_URL}#evals`;

export const T = {
  retellAuto: 0.85,
  retellAsk: 0.5,
  twoVersions: 0.8,
  routeConfidence: 0.6,
  verdictSupports: 0.7,
  verdictContradicts: 0.85,
  wrapUp: 0.75,
} as const;

export const FICTIONAL_LINE =
  "The Hallorans are a fictional demo family. The weather, prices and history in their footnotes are real.";
