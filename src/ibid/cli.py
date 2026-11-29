"""Operator commands, run on the Sprite.

    python -m ibid.cli init [--show-el-init] [--box-folder ID | --create-box-folder]
    python -m ibid.cli family add <slug> <name> [--public] [--label TEXT] [--home PLACE]
                                  [--box-folder ID | --create-box-folder]
    python -m ibid.cli family list

init prepares a fresh Sprite before its services start (database, secrets, the guestbook family) and is safe
to run on every deploy. family add creates a family, or fills in what an existing one is missing; running it
again changes nothing. --home sets the family's Home (a town, e.g. "Stroudsburg, Pennsylvania"): the family.md
Ibid writes carries it, and from then on the Home line in family.md is what counts.
"""

import argparse
import asyncio
import re
import sqlite3
import sys
from collections.abc import Sequence
from dataclasses import dataclass

from ibid import db
from ibid.config import Settings, get_settings, load_secrets
from ibid.familyfile import RESERVED_RELATIONS, flat, home_place
from ibid.gateway import GatewayClient, GatewayError, current_family
from ibid.pipeline.rows import GUESTBOOK_SLUG
from ibid.providers.box import Box
from ibid.routes.hooks import webhook_secret

USAGE = (
    "usage: python -m ibid.cli init [--show-el-init] [--box-folder ID | --create-box-folder]\n"
    "       python -m ibid.cli family add <slug> <name> [--public] [--label TEXT] [--home PLACE] "
    "[--box-folder ID | --create-box-folder]\n"
    "       python -m ibid.cli family list"
)
SHOW = "--show-el-init"
GUESTBOOK_NAME = "Guestbook"
GUESTBOOK_LABEL = "Stories from callers to the public demo line"
BOX_ROOT = "0"
BOX_FOLDER_NAME = "Ibid — {name}"
_SLUG = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_BOX_ID = re.compile(r"^[0-9]{1,20}$")


class UsageError(ValueError):
    pass


class Refused(RuntimeError):
    pass


@dataclass(frozen=True)
class FamilySpec:
    slug: str
    name: str
    public: bool = False
    label: str | None = None
    box_folder: str | None = None
    create_box_folder: bool = False
    home: str | None = None


def _open(settings: Settings) -> sqlite3.Connection:
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    conn = db.connect(settings.data_dir / "ibid.db")
    db.migrate(conn)
    return conn


async def create_box_folder(settings: Settings, conn: sqlite3.Connection, name: str) -> str:
    """A folder at the root of the Box connector's account (reused when one with this name exists),
    made through the Sprites gateway like every other Box call."""
    async with GatewayClient(conn=conn, ids=settings.connection_ids) as gw:
        try:
            await gw.discover()
        except GatewayError as exc:
            print(f"note: gateway discovery failed, using cached connections ({exc.provider} {exc.status})")
        return await Box(gw).ensure_folder(BOX_ROOT, name)


def ensure_family(conn: sqlite3.Connection, spec: FamilySpec, *, update: bool = True) -> tuple[int, bool]:
    """The family row for spec.slug: created when missing (pinecone_ns = slug); otherwise name, label and home
    are updated when update is set (label and home only when given), public only ever turned on, pinecone_ns
    and the Box folder only filled in when missing. A different Box folder than the one stored is refused.
    Returns (id, created)."""
    with db.transaction(conn):
        row = conn.execute("SELECT * FROM families WHERE slug=?", (spec.slug,)).fetchone()
        if row is None:
            cur = conn.execute(
                "INSERT INTO families(slug, name, box_folder_id, pinecone_ns, public, label, home_place) "
                "VALUES(?,?,?,?,?,?,?)",
                (spec.slug, spec.name, spec.box_folder, spec.slug, int(spec.public), spec.label, spec.home),
            )
            return int(cur.lastrowid or 0), True
        family_id = int(row["id"])
        if spec.box_folder and row["box_folder_id"] and row["box_folder_id"] != spec.box_folder:
            raise Refused(
                f"family {spec.slug} already has Box folder {row['box_folder_id']}; not changing it to {spec.box_folder}"
            )
        changes: dict[str, object] = {}
        if update and row["name"] != spec.name:
            changes["name"] = spec.name
        if update and spec.label is not None and row["label"] != spec.label:
            changes["label"] = spec.label
        if update and spec.home is not None and row["home_place"] != spec.home:
            changes["home_place"] = spec.home
        if spec.public and not row["public"]:
            changes["public"] = 1
        if not row["pinecone_ns"]:
            changes["pinecone_ns"] = spec.slug
        if spec.box_folder and not row["box_folder_id"]:
            changes["box_folder_id"] = spec.box_folder
        if changes:
            conn.execute(
                f"UPDATE families SET {', '.join(f'{k}=?' for k in changes)} WHERE id=?", (*changes.values(), family_id)
            )
        return family_id, False


def clear_guestbook_numbers(conn: sqlite3.Connection, family_id: int) -> int:
    """Nobody is phoned from the guestbook: drop numbers and call slots left on its narrators (other than the
    guest and household stand-ins Ibid makes), so no stale row can name a caller or be scheduled."""
    rows = conn.execute(
        "SELECT id, relation FROM narrators WHERE family_id=? AND (phone_e164 IS NOT NULL OR phone_verified_at IS NOT NULL "
        "OR tz IS NOT NULL OR call_day IS NOT NULL OR call_hour IS NOT NULL)",
        (family_id,),
    ).fetchall()
    ids = [int(r["id"]) for r in rows if str(r["relation"] or "").casefold() not in RESERVED_RELATIONS]
    conn.executemany(
        "UPDATE narrators SET phone_e164=NULL, phone_verified_at=NULL, tz=NULL, call_day=NULL, call_hour=NULL WHERE id=?",
        [(i,) for i in ids],
    )
    return len(ids)


def _box_folder_of(conn: sqlite3.Connection, family_id: int) -> str | None:
    row = conn.execute("SELECT box_folder_id FROM families WHERE id=?", (family_id,)).fetchone()
    return None if row is None or not row[0] else str(row[0])


def add_family(settings: Settings, conn: sqlite3.Connection, spec: FamilySpec, *, update: bool = True) -> int:
    """ensure_family, then (when asked and still missing) a Box folder made for it. For the guestbook, any
    phone number or call slot on its narrators is cleared."""
    family_id, _ = ensure_family(conn, spec, update=update)
    if spec.slug == GUESTBOOK_SLUG:
        cleared = clear_guestbook_numbers(conn, family_id)
        if cleared:
            print(f"cleared phone numbers and call times of {cleared} narrator(s) in the guestbook")
    if spec.create_box_folder and _box_folder_of(conn, family_id) is None:
        marker = current_family.set(family_id)
        try:
            folder = asyncio.run(create_box_folder(settings, conn, BOX_FOLDER_NAME.format(name=spec.name)))
        finally:
            current_family.reset(marker)
        ensure_family(conn, FamilySpec(spec.slug, spec.name, box_folder=folder), update=False)
    return family_id


def _guestbook_spec(box_folder: str | None, create: bool) -> FamilySpec:
    return FamilySpec(GUESTBOOK_SLUG, GUESTBOOK_NAME, True, GUESTBOOK_LABEL, box_folder, create)


def init(show_el_init: bool, box_folder: str | None = None, create_box_folder: bool = False) -> int:
    """Create the data dir and database, the secrets file (once, before the web app and worker race to
    make it) and the guestbook family every guest call is filed under. Safe to run again: nothing is
    regenerated. The el-init bearer is printed only when the secrets were just created or on request; the
    admin secret is never printed, only where it is stored."""
    settings = get_settings()
    conn = _open(settings)
    try:
        family_id = add_family(settings, conn, _guestbook_spec(box_folder, create_box_folder), update=False)
        folder = _box_folder_of(conn, family_id)
    finally:
        conn.close()
    secrets_path = settings.data_dir / "secrets.json"
    created = not secrets_path.exists()
    secrets = load_secrets(settings.data_dir)
    base = settings.sprite_url.rstrip("/") or "https://<sprite-url>"
    print(f"Ibid data directory: {settings.data_dir}")
    print(f"Secrets file (mode 0600): {secrets_path}" + (" (created now)" if created else ""))
    if folder:
        print(f"Guestbook family (slug {GUESTBOOK_SLUG}, public): Box folder {folder}")
    else:
        print(f"Guestbook family (slug {GUESTBOOK_SLUG}, public): no Box folder yet. Once the Box connector works, run")
        print(f"   python -m ibid.cli family add {GUESTBOOK_SLUG} {GUESTBOOK_NAME} --public --create-box-folder")
        print("   (or --box-folder <id> for a folder shared with the connector's account).")
    print()
    print("Operator steps")
    if created or show_el_init:
        print(f"1. ElevenLabs workspace secret for the init webhook, header Authorization = Bearer {webhook_secret(secrets.init)}")
    else:
        print("1. ElevenLabs init webhook bearer: not shown again; GET /api/setup/el-init-secret with the admin bearer,")
        print("   or run `python -m ibid.cli init --show-el-init`.")
    print(f"   Conversation initiation webhook URL: {base}/hooks/el-init")
    print(f"2. Admin calls (setup, debug) use the admin secret: read the \"admin\" value in {secrets_path} on the Sprite")
    print("   and send it as Authorization: Bearer <admin>. Never paste it into a ticket or chat.")
    print(f"3. Create the agent: POST {base}/api/setup/agent, then the waker: POST {base}/api/setup/waker")
    print("   (full steps in deploy/README.md).")
    return 0


def family_list() -> int:
    settings = get_settings()
    conn = _open(settings)
    try:
        rows = conn.execute("SELECT * FROM families ORDER BY id").fetchall()
    finally:
        conn.close()
    for r in rows:
        visibility = "public" if r["public"] else "private"
        folder = r["box_folder_id"] or "-"
        label = f"  {r['label']}" if r["label"] else ""
        print(f"{r['id']:>4}  {r['slug']:<24} {r['name']:<24} {visibility:<8} box {folder:<14} ns {r['pinecone_ns'] or '-'}{label}")
    return 0


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # type: ignore[override]
        raise UsageError(message)


def _parser() -> argparse.ArgumentParser:
    p = _Parser(prog="python -m ibid.cli", add_help=False)
    sub = p.add_subparsers(dest="command", required=True, parser_class=_Parser)
    init_p = sub.add_parser("init", add_help=False)
    init_p.add_argument(SHOW, action="store_true", dest="show")
    box = init_p.add_mutually_exclusive_group()
    box.add_argument("--box-folder")
    box.add_argument("--create-box-folder", action="store_true")
    fam = sub.add_parser("family", add_help=False)
    fsub = fam.add_subparsers(dest="action", required=True, parser_class=_Parser)
    add = fsub.add_parser("add", add_help=False)
    add.add_argument("slug")
    add.add_argument("name")
    add.add_argument("--public", action="store_true")
    add.add_argument("--label")
    add.add_argument("--home")
    box = add.add_mutually_exclusive_group()
    box.add_argument("--box-folder")
    box.add_argument("--create-box-folder", action="store_true")
    fsub.add_parser("list", add_help=False)
    return p


def _checked(args: argparse.Namespace) -> None:
    folder = getattr(args, "box_folder", None)
    if folder is not None and not _BOX_ID.match(folder):
        raise UsageError("a Box folder id is digits only")
    if getattr(args, "command", None) == "family" and args.action == "add":
        if not _SLUG.match(args.slug):
            raise UsageError("the slug may only contain lowercase letters, digits and '-'")
        if not flat(args.name):
            raise UsageError("the family name may not be empty")
        if args.label is not None and not flat(args.label):
            raise UsageError("the label may not be empty")
        if args.home is not None:
            if args.slug == GUESTBOOK_SLUG:
                raise UsageError("the guestbook has no home: its callers come from anywhere")
            if home_place(args.home) is None:
                raise UsageError('the home is a town, e.g. "Stroudsburg, Pennsylvania" (no street number or zip code)')


def main(argv: Sequence[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    try:
        args = _parser().parse_args(raw)
        _checked(args)
    except UsageError as exc:
        print(f"{USAGE}\nerror: {exc}", file=sys.stderr)
        return 2
    try:
        if args.command == "init":
            return init(args.show, args.box_folder, args.create_box_folder)
        if args.action == "list":
            return family_list()
        spec = FamilySpec(
            args.slug,
            flat(args.name),
            args.public,
            flat(args.label) if args.label is not None else None,
            args.box_folder,
            args.create_box_folder,
            home_place(args.home) if args.home is not None else None,
        )
        settings = get_settings()
        conn = _open(settings)
        try:
            family_id = add_family(settings, conn, spec)
            row = conn.execute("SELECT * FROM families WHERE id=?", (family_id,)).fetchone()
        finally:
            conn.close()
        print(
            f"family {row['slug']} (id {row['id']}): {row['name']}, {'public' if row['public'] else 'private'}, "
            f"Box folder {row['box_folder_id'] or 'not set'}, memory namespace {row['pinecone_ns']}, "
            f"home {row['home_place'] or 'not set'}"
        )
        return 0
    except Refused as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except GatewayError as exc:
        print(f"error: Box refused the request ({exc.provider} {exc.status})", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
