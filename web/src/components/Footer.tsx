import { Link } from "../router";
import { DOCS_URL, EVALS_URL, FICTIONAL_LINE, GITHUB_URL } from "../lib/config";

export function Footer() {
  return (
    <footer className="foot">
      <div className="wrap in">
        <nav aria-label="Footer">
          <Link href="/">Ibid</Link>
          <a href={GITHUB_URL} rel="noopener">GitHub</a>
          <a href={DOCS_URL} rel="noopener">Docs</a>
          <a href={EVALS_URL} rel="noopener">How well it works</a>
          <Link href="/computer">Agent's computer</Link>
        </nav>
        <p className="note">{FICTIONAL_LINE}</p>
      </div>
    </footer>
  );
}
