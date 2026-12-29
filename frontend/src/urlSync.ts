import { buildUrl } from "@/url";

/** The slice of the store the URL writer needs (the zustand hook fits). */
export interface UrlSyncStore {
  getState: () => {
    view: string;
    urlRestored: boolean;
    openStoryId: string | null;
    projectFilter: string | null;
    epicFilter: string | null;
    mergedFilter?: string | null;
    applyLocation: (loc: { pathname: string; search: string }) => Promise<void>;
  };
  subscribe: (listener: () => void) => () => void;
}

/** The slice of `window` the URL writer needs. */
export interface UrlSyncWindow {
  history: {
    pushState: (data: unknown, unused: string, url: string) => void;
    replaceState: (data: unknown, unused: string, url: string) => void;
  };
  location: { pathname: string; search: string };
  addEventListener: (type: "popstate", fn: () => void) => void;
  removeEventListener: (type: "popstate", fn: () => void) => void;
}

/**
 * Keeps the address bar live as the user navigates. Call it only once
 * `urlRestored` is true (see `startUrlSync`), so init defaults can never
 * clobber deep-link params before the restore has happened.
 *
 *   view change                  -> pushState    (back button steps views)
 *   filter / openStoryId change  -> replaceState (no history spam)
 *
 * popstate re-reads the location into the store; while that settles the
 * writer only tracks the URL (the browser already moved history).
 */
export function installUrlSync(store: UrlSyncStore, win: UrlSyncWindow): () => void {
  let lastView: string | null = null;
  let lastUrl: string | null = null;
  let settling = false; // suppress writes while a popstate is being applied

  const write = (url: string, push: boolean) => {
    if (push) win.history.pushState(null, "", url);
    else win.history.replaceState(null, "", url);
  };

  const urlFor = () => {
    const { view: v, openStoryId, projectFilter, epicFilter, mergedFilter } = store.getState();
    return { v, url: buildUrl(v as never, openStoryId, projectFilter, epicFilter, mergedFilter) };
  };

  // Install-time baseline: state was just restored from the URL, so these
  // normally agree. They differ when "/" is the entry point or a param was
  // ignored (stale `?story=`) -- normalise without adding a history entry.
  {
    const { v, url } = urlFor();
    lastView = v;
    lastUrl = win.location.pathname + win.location.search;
    if (lastUrl !== url) {
      win.history.replaceState(null, "", url);
      lastUrl = url;
    }
  }

  const sync = () => {
    const { v, url } = urlFor();
    const viewChanged = lastView !== null && lastView !== v;
    if (url !== lastUrl || viewChanged) {
      if (!settling) write(url, viewChanged);
      lastUrl = url;
    }
    lastView = v;
  };

  const unsub = store.subscribe(sync);

  const onPopState = () => {
    settling = true;
    store
      .getState()
      .applyLocation(win.location)
      .catch(() => {})
      .finally(() => {
        settling = false;
        // normalise: the browser already moved, but state may have ignored a
        // param (e.g. `?story=ghost`) -- rewrite in place, no new entry
        const { v, url } = urlFor();
        lastUrl = url;
        lastView = v;
        win.history.replaceState(null, "", url);
      });
  };
  win.addEventListener("popstate", onPopState);

  return () => {
    unsub();
    win.removeEventListener("popstate", onPopState);
  };
}

/**
 * Installs the URL writer exactly once, at the first state where
 * `urlRestored` is true (immediately when it already is). The returned
 * function removes the subscription and the installed writer.
 */
export function startUrlSync(store: UrlSyncStore, win: UrlSyncWindow): () => void {
  let installed: (() => void) | null = null;
  let unsubWait: (() => void) | null = null;

  const install = () => {
    if (installed) return;
    installed = installUrlSync(store, win);
  };

  if (store.getState().urlRestored) {
    install();
  } else {
    unsubWait = store.subscribe(() => {
      if (installed || !store.getState().urlRestored) return;
      unsubWait?.();
      unsubWait = null;
      install();
    });
    // the state may have flipped between the check and the subscribe
    if (store.getState().urlRestored && !installed) {
      unsubWait();
      unsubWait = null;
      install();
    }
  }

  return () => {
    unsubWait?.();
    unsubWait = null;
    installed?.();
    installed = null;
  };
}
