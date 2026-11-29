import re

from ibid.models import Claim
from ibid.sources import Found, SourceDeps, run_actor

EXCERPT_CHARS = 1200
_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_SKIP = re.compile(r"skip to (main )?content", re.IGNORECASE)
MAX_PAGE_CHARS = 200_000


def _table_rule(line: str) -> bool:
    """A markdown table's divider row, e.g. `|---|:---:|`."""
    bare = line.strip()
    return "---" in bare and not bare.strip("|:- \t")


def readable(markdown: str) -> str:
    """Page text a footnote can quote: images and link targets, skip-links and table rules dropped, table
    pipes and markup turned into plain spacing. Linear in the page size, which is capped."""
    text = _IMAGE.sub("", markdown[:MAX_PAGE_CHARS])
    text = _LINK.sub(r"\1", text)
    text = _SKIP.sub("", text)
    text = "\n".join(line for line in text.split("\n") if not _table_rule(line))
    text = re.sub(r"[|#*_>`]+", " ", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\s*\n\s*", "\n", text)
    return re.sub(r"\n{2,}", "\n", text).strip()


def _terms(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) >= 4 or w.isdigit()}


def focus(text: str, claim_text: str) -> str:
    """Start the excerpt at the line that shares the most words and numbers with the claim, so a footnote
    quotes the part of the page about it rather than the page's header."""
    lines = text.split("\n")
    wanted = _terms(claim_text)
    if not wanted or len(lines) < 2:
        return text
    scores = [len(wanted & _terms(line)) for line in lines]
    best = max(range(len(lines)), key=lambda i: (scores[i], -i))
    return "\n".join(lines[best:]) if scores[best] > 0 else text


async def lookup(claim: Claim, deps: SourceDeps) -> list[Found]:
    items = await run_actor("web", deps, "apify/rag-web-browser", {"query": claim.text, "maxResults": 3})
    out: list[Found] = []
    for item in items:
        meta = item.get("metadata") or {}
        url = meta.get("url")
        markdown = readable(str(item.get("markdown") or ""))
        if not url or not markdown:
            continue
        out.append(
            Found(
                source="web",
                url=str(url),
                title=" ".join(str(meta.get("title") or url).split()),
                published=None,
                excerpt=focus(markdown, claim.text)[:EXCERPT_CHARS],
                image_url=None,
                raw=item,
            )
        )
    return out
