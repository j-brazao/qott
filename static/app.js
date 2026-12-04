"use strict";

const $ = (id) => document.getElementById(id);
const booth = document.body.dataset.booth === "true";
const formPage = document.body.dataset.form;
const fixedSet = document.body.dataset.set;
const english = document.documentElement.lang === "en";
const translations = JSON.parse($("translations").textContent);
const t = (message, values = {}) => (translations[message] ?? message)
  .replace(/\{(\w+)\}/g, (match, key) => values[key] ?? match);
const modes = { open: t("Open"), readonly: t("Read-only"), closed: t("Closed") };
let state = null;
let setHistory = "";
let stateGeneration = 0;
let lastQueue = "";
let refreshing = false;
let noticeTimer;

async function api(url, data, signal) {
  const options = data === undefined ? {} : {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(data),
  };
  const endpoint = new URL(url, window.location.origin);
  endpoint.searchParams.set("lang", english ? "en" : "pt");
  const response = await fetch(endpoint, { ...options, signal });
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(payload.error || t("qott is temporarily unavailable."));
    error.status = response.status;
    throw error;
  }
  return payload;
}

function notify(message, error = false) {
  const notice = $("notice");
  clearTimeout(noticeTimer);
  notice.dataset.error = String(error);
  notice.textContent = message;
  notice.hidden = false;
  noticeTimer = setTimeout(() => { notice.hidden = true; }, error ? 6500 : 3200);
}

async function refresh(force = false) {
  if (refreshing && !force) return;
  const generation = ++stateGeneration;
  refreshing = true;
  const selected = booth ? setHistory : fixedSet;
  const route = booth ? "/api/dj/state" : "/api/state";
  try {
    const next = await api(route + (selected ? "?set=" + encodeURIComponent(selected) : ""));
    if (generation !== stateGeneration) return;
    const sessionChanged = next.session?.id !== state?.session?.id || next.session?.mode !== state?.session?.mode;
    next.received = Date.now();
    state = next;
    if (booth) renderBooth();
    else {
      if (sessionChanged) clearSearch();
      renderAudience();
    }
    renderQueue();
  } catch (error) {
    if (generation !== stateGeneration) return;
    if (booth && error.status === 401) {
      state = null;
      $("login-panel").hidden = false;
      $("booth-panel").hidden = true;
      $("queue").hidden = true;
    } else {
      if (!booth && !state) $("session-title").textContent = t(error.status === 404 ? "Set unavailable" : "Could not connect");
      if (force) notify(error.message, true);
    }
  } finally {
    if (generation === stateGeneration) refreshing = false;
  }
}

function cooldown() {
  if (!state?.next_at) return 0;
  const elapsed = Math.floor((Date.now() - state.received) / 1000);
  return Math.max(0, state.next_at - state.now - elapsed);
}

function renderAudience() {
  const session = state.session;
  const badge = $("mode");
  $("session-title").textContent = session?.title || t("Waiting for a set");
  badge.hidden = !session;
  if (session) {
    badge.textContent = modes[session.mode];
    badge.dataset.mode = session.mode;
  }
  const remaining = cooldown();
  const timer = Math.floor(remaining / 60) + ":" + String(remaining % 60).padStart(2, "0");
  $("session-help").textContent = {
    open: remaining ? t("You can make another request in {time}.", { time: timer }) : t("You can request one track every 10 minutes."),
    readonly: t("Follow the queue while requests and voting are paused."),
    closed: t("The DJ has closed this session."),
  }[session?.mode] || t("The DJ hasn’t started a session yet.");
  $("search-form").hidden = session?.mode !== "open" || remaining > 0;
  if ($("search-form").hidden) $("search-results").hidden = true;
  $("guest").textContent = t("Guest {id}", { id: state.guest });
}

function renderBooth() {
  const session = state.session;
  $("login-panel").hidden = true;
  $("booth-panel").hidden = false;
  $("dj-name").textContent = state.name;
  $("booth-set").hidden = !session;
  if (!session) return;

  const history = $("set-history");
  const options = JSON.stringify(state.sets);
  if (history.dataset.options !== options) {
    history.replaceChildren(...state.sets.map(({ id, title, mode }) => new Option(title + " · " + modes[mode], id)));
    history.dataset.options = options;
  }
  history.value = session.id;
  $("modes").querySelectorAll("button").forEach((button) => {
    button.disabled = false;
    button.setAttribute("aria-pressed", String(session.mode === button.dataset.mode));
  });
  $("mode-help").textContent = t({
    open: "Guests can request tracks and vote.",
    readonly: "Guests can see the queue. Requests and voting are paused.",
    closed: "The queue is hidden from guests.",
  }[session.mode]);
  $("join-link").href = state.join_url;
  const qrUrl = "/api/dj/sets/" + session.id + "/qr.png";
  if ($("qr").getAttribute("src") !== qrUrl) $("qr").src = qrUrl;
  $("qr").hidden = false;
  $("download-qr").href = qrUrl;
}

function trackRow(track, description) {
  const row = document.createElement("li");
  row.className = "track";
  const art = document.createElement(track.art ? "img" : "span");
  art.className = "track-picture";
  if (track.art) {
    art.src = track.art;
    art.alt = "";
    art.loading = "lazy";
  } else {
    art.textContent = "♪";
    art.setAttribute("aria-hidden", "true");
  }
  const content = document.createElement("div");
  content.className = "track-content";
  const title = document.createElement("a");
  title.href = "https://open.spotify.com/track/" + track.spotify_id;
  title.target = "_blank";
  title.rel = "noopener";
  title.className = "track-title";
  title.textContent = track.title;
  const detail = document.createElement("p");
  detail.className = "track-detail";
  detail.textContent = [track.artists, description].filter(Boolean).join(" · ");
  content.append(title, detail);
  row.append(art, content);
  return row;
}

function action(label, handler) {
  const button = document.createElement("button");
  button.type = "button";
  button.textContent = label;
  button.addEventListener("click", async () => {
    button.disabled = true;
    try { await handler(); }
    catch (error) { notify(error.message, true); }
    finally { button.disabled = false; }
  });
  return button;
}

function renderQueue() {
  const session = state?.session;
  const visible = Boolean(session && (booth || session.mode !== "closed"));
  $("queue").hidden = !visible;
  if (!visible) return;
  const requests = state.requests;
  const signature = JSON.stringify([session.id, session.mode, requests]);
  if (signature === lastQueue) return;
  lastQueue = signature;
  const queued = requests.filter((track) => track.status === "queued").length;
  $("queue-count").textContent = t("{count} queued", { count: queued });
  $("empty").hidden = requests.length > 0;
  const focused = document.activeElement?.dataset.queueAction;
  let replacement;
  const rows = requests.map((track) => {
    const description = { played: t("Played"), dismissed: t("Dismissed"), queued: "" }[track.status];
    const row = trackRow(track, [description, track.own ? t("Your request") : ""].filter(Boolean).join(" · "));
    const group = document.createElement("div");
    group.className = "actions";
    const add = (name, button) => {
      button.dataset.queueAction = track.id + ":" + name;
      if (focused === button.dataset.queueAction) replacement = button;
      group.append(button);
    };
    const endpoint = "/api/" + (booth ? "dj/" : "") + "sets/" + session.id + "/requests/" + track.id;
    const update = async (suffix, payload, message) => {
      await api(endpoint + suffix, payload);
      await refresh(true);
      if (message) notify(t(message));
    };
    if (booth) {
      const votes = document.createElement("span");
      votes.className = "muted small";
      votes.textContent = "👍 " + track.up + " · 👎 " + track.down;
      group.append(votes);
      if (track.status === "queued") {
        add("played", action(t("Mark played"), () => update("", { status: "played" }, "Marked as played.")));
        add("dismiss", action(t("Dismiss"), () => update("", { status: "dismissed" }, "Request dismissed.")));
      } else {
        add("restore", action(t("Restore to queue"), () => update("", { status: "queued" }, "Request restored.")));
      }
    } else if (session.mode === "open" && track.status === "queued" && !track.own) {
      for (const [value, icon, count, label] of [
        [1, "👍", track.up, "Thumbs up for {track}, {count} votes"],
        [-1, "👎", track.down, "Thumbs down for {track}, {count} votes"],
      ]) {
        const button = action(icon + " " + count, () => update("/vote", { value: track.my_vote === value ? 0 : value }));
        button.setAttribute("aria-label", t(label, { track: track.title, count }));
        button.setAttribute("aria-pressed", String(track.my_vote === value));
        add(value, button);
      }
    } else {
      const votes = document.createElement("span");
      votes.className = "muted small";
      votes.textContent = "👍 " + track.up + " · 👎 " + track.down;
      group.append(votes);
      if (session.mode === "open" && track.status === "queued" && track.own) {
        add("remove", action(t("Remove"), () => update("/withdraw", {}, "Request removed.")));
      }
    }
    row.append(group);
    return row;
  });
  $("requests").replaceChildren(...rows);
  replacement?.focus();
}

let searchTimer;
let searchController;
let searchQuery = "";

function clearSearch() {
  clearTimeout(searchTimer);
  searchController?.abort();
  searchController = undefined;
  searchQuery = "";
  $("search-results").hidden = true;
  $("results").replaceChildren();
}

function normalizedQuery(value) {
  return value.trim().replace(/\s+/g, " ");
}

async function searchTracks(query) {
  const session = state?.session;
  if (session?.mode !== "open" || cooldown() || [...query].length < 2 || query === searchQuery) return;
  clearSearch();
  searchQuery = query;
  const controller = new AbortController();
  searchController = controller;
  const root = "/api/sets/" + session.id;
  $("search-results").hidden = false;
  $("search-caption").textContent = t("Searching Spotify…");
  try {
    const { tracks } = await api(root + "/search?q=" + encodeURIComponent(query), undefined, controller.signal);
    if (controller.signal.aborted) return;
    $("search-caption").textContent = t(tracks.length ? "Spotify results" : "No tracks found. Try another title or artist.");
    $("results").replaceChildren(...tracks.map((track) => {
      const row = trackRow(track, "");
      row.append(action(t("Request"), async () => {
        try {
          await api(root + "/requests", { selection: track.selection });
          clearSearch();
          $("search-form").reset();
          notify(t("Request sent to the DJ."));
        } finally {
          await refresh(true);
        }
      }));
      return row;
    }));
  } catch (error) {
    if (!controller.signal.aborted) {
      searchQuery = "";
      $("search-caption").textContent = error.status ? error.message : t("qott is temporarily unavailable.");
    }
  }
}

async function handleForm(form, handler) {
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const button = form.querySelector("button");
    if (button.disabled) return;
    button.disabled = true;
    try { await handler(new FormData(form)); }
    catch (error) {
      if (formPage) formStatus(error.message, true);
      else notify(error.message, true);
    }
    finally { button.disabled = false; }
  });
}

function formStatus(message, error = false) {
  const status = $("form-status");
  status.textContent = message;
  status.dataset.error = String(error);
  status.hidden = false;
}

if (formPage) {
  const form = $("standalone-form");
  const token = window.location.hash.slice(1);
  if (formPage === "reset-password") {
    if (token) {
      history.replaceState(null, "", window.location.pathname);
      document.querySelectorAll(".languages a").forEach((link) => {
        link.addEventListener("click", (event) => {
          if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
          event.preventDefault();
          const target = new URL(link.href);
          target.hash = token;
          window.location.assign(target);
        });
      });
    } else {
      form.hidden = true;
      formStatus(t("Open the link from your password reset email."), true);
    }
  }
  handleForm(form, async (fields) => {
    const data = Object.fromEntries(fields);
    if (formPage === "reset-password") data.token = token;
    await api(formPage === "contact" ? "/api/contact" : "/api/dj/" + formPage, data);
    form.reset();
    if (formPage === "register") {
      window.location.assign("/dj");
    } else {
      if (formPage !== "contact") form.hidden = true;
      formStatus(t({
        "contact": "Your message was sent.",
        "forgot-password": "If an account uses that email, a reset link is on its way.",
        "reset-password": "Your password was updated. You can now sign in.",
      }[formPage]));
    }
  });
} else if (booth) {
  handleForm($("login-form"), async (fields) => {
    await api("/api/dj/login", Object.fromEntries(fields));
    $("login-form").reset();
    await refresh(true);
  });
  handleForm($("new-set-form"), async (fields) => {
    if (state?.sets.some((session) => session.mode === "open") &&
        !window.confirm(t("Create a new session and switch the open session to read-only?"))) return;
    await api("/api/dj/sets", { title: fields.get("title") });
    $("new-set-form").reset();
    setHistory = "";
    await refresh(true);
    notify(t("Set created. Requests are open."));
  });
  $("set-history").addEventListener("change", () => {
    setHistory = $("set-history").value;
    refresh(true);
  });
  $("modes").addEventListener("click", async (event) => {
    const button = event.target.closest("button[data-mode]");
    const session = state?.session;
    if (!button || !session || session.mode === button.dataset.mode) return;
    const mode = button.dataset.mode;
    if (mode === "open" && state.sets.some((item) => item.mode === "open" && item.id !== session.id) &&
        !window.confirm(t("Open this session and switch the other open session to read-only?"))) return;
    setHistory = session.id;
    $("modes").querySelectorAll("button").forEach((item) => { item.disabled = true; });
    try { await api("/api/dj/sets/" + session.id + "/mode", { mode }); }
    catch (error) { notify(error.message, true); }
    finally { await refresh(true); }
  });
  $("logout").addEventListener("click", async () => {
    try {
      await api("/api/dj/logout", {});
      setHistory = "";
      await refresh(true);
    } catch (error) { notify(error.message, true); }
  });
} else {
  const queryInput = $("query");
  queryInput.addEventListener("input", (event) => {
    clearSearch();
    const query = normalizedQuery(queryInput.value);
    if (!event.isComposing && [...query].length >= 3) {
      searchTimer = setTimeout(() => searchTracks(query), 450);
    }
  });
  queryInput.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !$("search-results").hidden) {
      event.preventDefault();
      clearSearch();
    } else if (event.key === "ArrowDown" && !$("search-results").hidden) {
      const firstRequest = $("results").querySelector("button");
      if (firstRequest) {
        event.preventDefault();
        firstRequest.focus();
      }
    }
  });
  handleForm($("search-form"), async (fields) => {
    clearTimeout(searchTimer);
    await searchTracks(normalizedQuery(fields.get("q")));
  });
  setInterval(() => { if (state) renderAudience(); }, 1000);
}

if (!formPage) {
  refresh(true);
  setInterval(() => { if (!document.hidden) refresh(); }, booth ? 3500 : 6000);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(true); });
}
