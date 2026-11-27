import re
import tempfile
from pathlib import Path

import typst

TEMPLATE = Path(__file__).resolve().parent.parent / "book" / "template.typ"
_SPECIAL = set("\\#$*_@<>[]`~/")
_TRAILER = re.compile(r"^<!--\s*ibid:.*-->\s*$")
_HELD = re.compile(r"<!--\s*ibid:story=\S+\s+held\s*-->")
_DEF = re.compile(r"^\[\^(\d+)\]:\s?(.*)$")
_INLINE = re.compile(
    r"\[\^(?P<ref>\d+)\]"
    r"|\*\*(?P<bold>.+?)\*\*"
    r"|\*(?P<ital>[^*]+?)\*"
    r"|\[(?P<ltext>[^\]]+)\]\((?P<url>[^)\s]+)\)"
)


def escape(text: str) -> str:
    return "".join("\\" + c if c in _SPECIAL else c for c in text)


def _lead(text: str) -> str:
    if text and text[0] in "=+-":
        return "\\" + text
    return re.sub(r"^(\d+)\.", lambda m: m.group(1) + "\\.", text)


def _string(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _inline(text: str, defs: dict[str, str], in_footnote: bool = False) -> str:
    out: list[str] = []
    pos = 0
    for m in _INLINE.finditer(text):
        out.append(escape(text[pos : m.start()]))
        pos = m.end()
        if m.group("ref") is not None:
            note = defs.get(m.group("ref"))
            if note is not None and not in_footnote:
                out.append(f"#footnote[{_inline(note, defs, True)}]")
        elif m.group("bold") is not None:
            out.append(f"#strong[{_inline(m.group('bold'), defs, in_footnote)}]")
        elif m.group("ital") is not None:
            out.append(f"#emph[{_inline(m.group('ital'), defs, in_footnote)}]")
        else:
            out.append(f"#link({_string(m.group('url'))})[{_inline(m.group('ltext'), defs, in_footnote)}]")
    out.append(escape(text[pos:]))
    return "".join(out)


def is_held(md: str) -> bool:
    return _HELD.search(md) is not None


def chapter_to_typst(md: str) -> str:
    if is_held(md):
        return ""
    defs: dict[str, str] = {}
    lines: list[str] = []
    for line in md.splitlines():
        if _TRAILER.match(line):
            continue
        m = _DEF.match(line)
        if m:
            defs[m.group(1)] = m.group(2)
        else:
            lines.append(line)
    blocks: list[str] = []
    para: list[str] = []
    quote: list[str] = []
    bullets: list[str] = []

    def flush() -> None:
        if para:
            blocks.append(_lead(_inline(" ".join(para), defs)))
            para.clear()
        if quote:
            blocks.append(f"#quote(block: true)[{_inline(' '.join(quote), defs)}]")
            quote.clear()
        if bullets:
            blocks.append("\n".join(f"- {_inline(b, defs)}" for b in bullets))
            bullets.clear()

    for raw in lines:
        line = raw.strip()
        heading = re.match(r"^(#{1,6})\s+(.*)$", line)
        if not line:
            flush()
        elif heading:
            flush()
            level = 1 if len(heading.group(1)) == 1 else 3
            blocks.append("=" * level + " " + _inline(heading.group(2), defs))
        elif line.startswith(">"):
            if para or bullets:
                flush()
            quote.append(line.lstrip(">").strip())
        elif line.startswith("- "):
            if para or quote:
                flush()
            bullets.append(line[2:].strip())
        else:
            if quote or bullets:
                flush()
            para.append(line)
    flush()
    return "\n\n".join(blocks)


def build(
    family_name: str,
    chapters: list[str],
    clippings: dict[str, bytes] | None = None,
    label: str | None = None,
    title: str | None = None,
) -> bytes:
    """The book PDF. title replaces the default "The <family> family — stories" on the title page."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "template.typ").write_text(TEMPLATE.read_text(encoding="utf-8"), encoding="utf-8")
        for name, data in (clippings or {}).items():
            (root / Path(name).name).write_bytes(data)
        body = "\n\n".join(chapter_to_typst(c) for c in chapters)
        main = (
            '#import "template.typ": ibid-book\n'
            f"#show: ibid-book.with({_string(family_name)}, label: {_string(label) if label else 'none'}, "
            f"title: {_string(title) if title else 'none'})\n\n{body}\n"
        )
        src = root / "main.typ"
        src.write_text(main, encoding="utf-8")
        return bytes(typst.compile(str(src)))
