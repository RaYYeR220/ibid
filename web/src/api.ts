// Response shapes of the Sprite's read API (src/ibid/routes). Anonymous viewers only ever see public families.

export type Family = {
  family: { slug: string; name: string; public: boolean; label: string | null };
  narrators: { id: number; name: string; relation: string | null }[];
  counts: { stories: number; tellings: number; footnotes: number; open_reviews: number };
  book: { name: string; url: string } | null;
};

export type StoryRow = {
  id: number;
  title: string;
  status: string;
  tellings: number;
  footnotes: number;
  last_told: string | null;
  narrators: string[];
};

export type Telling = { id: number; narrator: string; call_date: string | null; text: string };
export type Evidence = {
  id: number;
  source: string;
  title: string | null;
  url: string | null;
  published: string | null;
  excerpt: string | null;
};
export type Claim = {
  id: number;
  text: string;
  kind: string | null;
  route: string | null;
  route_p: number | null;
  status: string | null;
  evidence: Evidence[];
};
export type Footnote = { id: number; claim_id: number; verdict: "supports" | "contradicts" | "context"; p: number | null; text: string };
export type Disagreement = {
  id: number;
  story_a: number;
  story_b: number | null;
  field: string;
  version_a: string | null;
  version_b: string | null;
  p: number | null;
};
export type Decision = {
  id: number;
  kind: string;
  p: number | null;
  confidence: number | null;
  action: "auto" | "ask" | "skip" | "hold" | null;
  subject_type?: string | null;
  subject_id?: number | null;
  created_at?: string;
};

export type Story = {
  id: number;
  family: string;
  title: string;
  summary: string | null;
  status: string;
  tellings: Telling[];
  details: { id: number; text: string; source: string }[];
  claims: Claim[];
  footnotes: Footnote[];
  disagreements: Disagreement[];
  decisions: Decision[];
};

export type Review = { id: number; family: string; prompt: string; p: number | null };

export type Computer = {
  sprite: { url: string | null; name: string | null };
  last_wake_unix: number | null;
  providers: string[];
  version: string;
  checkpoints: { count: number } | { id: string; created_at: string | null; comment: string | null }[];
  jobs: { queued_or_running?: number; by_status?: Record<string, number> };
};

export type GatewayRow = {
  provider: string;
  method: string;
  path: string;
  status: number | null;
  ms: number | null;
  created_at: string;
};

export type CallSession = {
  signed_url: string;
  dynamic_variables: Record<string, string>;
  call_ref?: string;
};

export class ApiError extends Error {
  constructor(
    readonly status: number,
    message: string,
    readonly retryAfter: number | null = null,
  ) {
    super(message);
  }
}

export async function get<T>(path: string, signal?: AbortSignal): Promise<T> {
  const res = await fetch(path, { headers: { Accept: "application/json" }, signal, cache: "no-store" });
  if (!res.ok) {
    let message = res.statusText;
    try {
      const body = (await res.json()) as { error?: string };
      if (body.error) message = body.error;
    } catch {
      /* not JSON */
    }
    const ra = Number(res.headers.get("Retry-After"));
    throw new ApiError(res.status, message, Number.isFinite(ra) && ra > 0 ? ra : null);
  }
  return (await res.json()) as T;
}

export const api = {
  family: (slug: string, s?: AbortSignal) => get<Family>(`/api/families/${encodeURIComponent(slug)}`, s),
  stories: (slug: string, s?: AbortSignal) => get<StoryRow[]>(`/api/families/${encodeURIComponent(slug)}/stories`, s),
  story: (id: number, s?: AbortSignal) => get<Story>(`/api/stories/${id}`, s),
  reviews: (slug: string, s?: AbortSignal) => get<Review[]>(`/api/reviews?family=${encodeURIComponent(slug)}`, s),
  decisions: (slug: string, limit: number, s?: AbortSignal) =>
    get<Decision[]>(`/api/ledger/decisions?family=${encodeURIComponent(slug)}&limit=${limit}`, s),
  gateway: (limit: number, s?: AbortSignal) => get<GatewayRow[]>(`/api/ledger/gateway?limit=${limit}`, s),
  computer: (s?: AbortSignal) => get<Computer>(`/api/computer`, s),
  session: () => get<CallSession>(`/api/call/session`),
};
