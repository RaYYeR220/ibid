import { Link, usePath } from "../router";
import { GITHUB_URL } from "../lib/config";

export function Mark() {
  return (
    <svg width="22" height="22" viewBox="0 0 22 22" aria-hidden="true">
      <circle cx="6" cy="8" r="1.6" fill="#b4abc8" />
      <circle cx="9" cy="14" r="1.6" fill="#b4abc8" />
      <circle cx="4.5" cy="15" r="1.3" fill="#857c98" />
      <circle cx="16" cy="10.5" r="3" fill="#7b61ff" />
      <path d="M6 8L16 10.5M9 14l7-3.5" stroke="#7b61ff" strokeWidth="1" opacity=".7" />
    </svg>
  );
}

export function Nav({ over = false }: { over?: boolean }) {
  const path = usePath();
  const cur = (p: string) => (path === p || path.startsWith(p + "/") ? "page" : undefined);
  return (
    <header className={over ? "nav over" : "nav"}>
      <div className="in">
        <Link className="brand" href="/" aria-label="Ibid home">
          <Mark />
          Ibid
        </Link>
        <nav className="links" aria-label="Main">
          <Link className="opt" href="/#how">
            How it works
          </Link>
          <Link href="/family/hallorans" aria-current={cur("/family/hallorans")}>
            The Hallorans
          </Link>
          <Link className="opt" href="/family/guestbook" aria-current={cur("/family/guestbook")}>
            Guestbook
          </Link>
          <Link href="/computer" aria-current={cur("/computer")}>
            Agent's computer
          </Link>
          <Link className="keep" href="/talk" aria-current={cur("/talk")}>
            Talk to Ibid
          </Link>
          <a className="gh" href={GITHUB_URL} rel="noopener">
            GitHub
          </a>
        </nav>
      </div>
    </header>
  );
}
