// A native close event can arrive after showModal() has already opened a new session.
const sessions = new WeakMap();

export function dialogSession(dialog) {
  sessions.get(dialog)?.abort();
  const life = new AbortController();
  sessions.set(dialog, life);
  const { signal } = life;
  signal.addEventListener("abort", () => sessions.delete(dialog), { once: true });
  dialog.addEventListener("beforetoggle", event => {
    if (event.newState === "closed") life.abort();
  }, { signal });
  // Fallback for browsers without beforetoggle. Ignore an older session's queued event.
  dialog.addEventListener("close", () => {
    if (!dialog.open) life.abort();
  }, { signal });
  return life;
}
