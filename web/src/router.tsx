import { useEffect, useSyncExternalStore, type AnchorHTMLAttributes, type MouseEvent } from "react";

const listeners = new Set<() => void>();

function subscribe(cb: () => void): () => void {
  listeners.add(cb);
  window.addEventListener("popstate", cb);
  return () => {
    listeners.delete(cb);
    window.removeEventListener("popstate", cb);
  };
}

function snapshot(): string {
  return window.location.pathname;
}

export function navigate(to: string): void {
  const url = new URL(to, window.location.href);
  if (url.origin !== window.location.origin) {
    window.location.href = to;
    return;
  }
  const samePage = url.pathname === window.location.pathname;
  window.history.pushState(null, "", url.pathname + url.search + url.hash);
  listeners.forEach((cb) => cb());
  if (url.hash) {
    // the target may only exist once the new page has rendered
    let tries = 0;
    const seek = () => {
      const el = document.getElementById(url.hash.slice(1));
      if (el) el.scrollIntoView();
      else if (tries++ < 20) requestAnimationFrame(seek);
    };
    requestAnimationFrame(seek);
  } else if (!samePage) {
    window.scrollTo(0, 0);
  }
}

export function usePath(): string {
  return useSyncExternalStore(subscribe, snapshot, () => "/");
}

export type Route =
  | { name: "landing" }
  | { name: "talk" }
  | { name: "family"; slug: string }
  | { name: "story"; id: number }
  | { name: "computer" }
  | { name: "missing" };

export function match(path: string): Route {
  const clean = path.replace(/\/+$/, "") || "/";
  if (clean === "/") return { name: "landing" };
  if (clean === "/talk") return { name: "talk" };
  if (clean === "/computer") return { name: "computer" };
  const fam = /^\/family\/([a-z0-9-]+)$/i.exec(clean);
  if (fam) return { name: "family", slug: fam[1].toLowerCase() };
  const story = /^\/story\/(\d+)$/.exec(clean);
  if (story) return { name: "story", id: Number(story[1]) };
  return { name: "missing" };
}

type LinkProps = AnchorHTMLAttributes<HTMLAnchorElement> & { href: string };

/** An in-app link: plain clicks navigate without a reload; modified clicks behave like any link. */
export function Link({ href, onClick, ...rest }: LinkProps) {
  const handle = (e: MouseEvent<HTMLAnchorElement>) => {
    onClick?.(e);
    if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    if (rest.target && rest.target !== "_self") return;
    const url = new URL(href, window.location.href);
    if (url.origin !== window.location.origin) return;
    e.preventDefault();
    navigate(href);
  };
  return <a href={href} onClick={handle} {...rest} />;
}

export function useTitle(title: string): void {
  useEffect(() => {
    document.title = title;
  }, [title]);
}
