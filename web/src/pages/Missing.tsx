import "../styles/app.css";
import { Nav } from "../components/Nav";
import { Footer } from "../components/Footer";
import { Link, useTitle } from "../router";

export function Missing() {
  useTitle("Not found · Ibid");
  return (
    <>
      <Nav />
      <main id="main" className="page">
        <div className="wrap">
          <h1 className="h-app">Nothing here.</h1>
          <p className="intro">This page doesn't exist. The stories are in the archive.</p>
          <p style={{ marginTop: 24, display: "flex", gap: 10, flexWrap: "wrap" }}>
            <Link className="btn pri sm" href="/family/hallorans">
              <i />
              Meet the Hallorans
            </Link>
            <Link className="btn sec sm" href="/">
              Back to the start
            </Link>
          </p>
        </div>
      </main>
      <Footer />
    </>
  );
}
