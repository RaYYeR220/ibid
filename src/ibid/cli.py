"""Operator commands: `python -m ibid.cli init` prepares a fresh Sprite before its services start."""

import sys
from collections.abc import Sequence

from ibid import calltoken, db
from ibid.config import get_settings, load_secrets
from ibid.routes.hooks import webhook_secret

USAGE = "usage: python -m ibid.cli init"


def init() -> int:
    """Create the data dir and database, and the secrets file (once, before the web app and worker race to
    make it). Safe to run again: nothing is regenerated. Prints the next steps for the operator; the admin
    secret is never printed, only where it is stored."""
    settings = get_settings()
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    conn = db.connect(settings.data_dir / "ibid.db")
    try:
        db.migrate(conn)
    finally:
        conn.close()
    secrets = load_secrets(settings.data_dir)
    base = settings.sprite_url.rstrip("/") or "https://<sprite-url>"
    secrets_path = settings.data_dir / "secrets.json"
    print(f"Ibid data directory: {settings.data_dir}")
    print(f"Secrets file (mode 0600): {secrets_path}")
    print()
    print("Operator steps")
    print(f"1. ElevenLabs workspace secret for the init webhook, header Authorization = Bearer {webhook_secret(secrets.init)}")
    print(f"   Conversation initiation webhook URL: {base}/hooks/el-init")
    print(f"2. Admin calls (setup, debug) use the admin secret: read the \"admin\" value in {secrets_path} on the Sprite")
    print("   (sprite exec -- python -c ...), send it as Authorization: Bearer <admin>. Never paste it into a ticket or chat.")
    print(f"3. Create the agent: POST {base}/api/setup/agent, then the waker: POST {base}/api/setup/waker")
    print("   (full steps in deploy/README.md).")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args == ["init"]:
        return init()
    print(USAGE, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
