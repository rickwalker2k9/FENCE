// Visit, video and chat tracking for Faith's pages. On a personal link
// (?g=TOKEN) events are tied to that guest; otherwise they're anonymous.
(function () {
  const g = new URLSearchParams(location.search).get("g") || "";
  let visitor = "";
  try { visitor = localStorage.getItem("faith-vid") || ""; if (!visitor) { visitor = (crypto.randomUUID ? crypto.randomUUID() : String(Math.random()).slice(2)); localStorage.setItem("faith-vid", visitor); } } catch {}
  const page = location.pathname === "/" ? "faith" : location.pathname.replace(/^\/|\.html$/g, "");
  const device = /iPhone|Android.+Mobile|Mobile/i.test(navigator.userAgent) ? "phone" : /iPad|Android|Tablet/i.test(navigator.userAgent) ? "tablet" : "computer";
  function event(type, data) {
    const body = JSON.stringify({ visitor, type, page, device, data: data || {} });
    const url = "/api/event" + (g ? "?g=" + encodeURIComponent(g) : "");
    try {
      if (navigator.sendBeacon && navigator.sendBeacon(url, new Blob([body], { type: "application/json" }))) return;
    } catch {}
    fetch(url, { method: "POST", keepalive: true, headers: { "content-type": "application/json" }, body }).catch(() => {});
  }
  function video(el, name) {
    let watched = 0, last = null, furthest = 0, started = false, reported = 0;
    const tick = () => {
      const t = el.currentTime;
      if (last !== null && !el.paused && t > last && t - last < 2) watched += t - last;
      last = t; furthest = Math.max(furthest, t);
    };
    const report = (why) => {
      if (!started || watched - reported < 0.5 && why !== "ended") return;
      reported = watched;
      event("video_watch", { video: name, why, watched: Math.round(watched), furthest: Math.round(furthest), length: Math.round(el.duration || 0), finished: why === "ended" || (el.duration && furthest >= el.duration - 1) });
    };
    el.addEventListener("play", () => { if (!started) { started = true; event("video_play", { video: name }); } last = el.currentTime; });
    el.addEventListener("timeupdate", tick);
    el.addEventListener("seeking", () => { last = null; });
    el.addEventListener("pause", () => { tick(); report("paused"); });
    el.addEventListener("ended", () => { tick(); report("ended"); });
    addEventListener("pagehide", () => { tick(); report("left page"); });
    document.addEventListener("visibilitychange", () => { if (document.hidden) { tick(); report("left page"); } });
  }
  window.FaithTrack = { event, video };
  event("visit", { referrer: document.referrer ? new URL(document.referrer).hostname : "" });
})();
