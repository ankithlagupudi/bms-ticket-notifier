#!/usr/bin/env python3
"""BookMyShow ticket-release watcher.

Polls BookMyShow for each watch in config.json. The primary signal is a
date flipping from NOT_OPEN (greyed out) to BOOKABLE/AVAILABLE; new
showtimes and sold-out -> available flips alert too.

Design rules learned from the previous GitHub-Actions-only version:
- A blocked fetch (HTTP 403 from a datacenter IP) must FAIL LOUDLY:
  non-zero exit, state untouched, push alert at failure thresholds.
  The old version exited 0 on 403, so runs stayed green and silent.
- State is merged, never overwritten wholesale: a failed per-date fetch
  keeps that date's previously known shows.
- No email. Push only: Telegram (primary) and/or ntfy.sh.

Stdlib-only by default. If curl_cffi is installed it is preferred for
the fetch (TLS/browser impersonation helps against bot walls on
datacenter IPs). BMS_PROXY optionally routes fetches via a proxy
(e.g. a residential proxy) when plain datacenter egress is blocked.
"""

import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

API_URL = ("https://in.bookmyshow.com/api/movies-data/v4/"
           "showtimes-by-event/primary-dynamic")
STATE_FILE = Path(os.getenv("BMS_STATE", "state.json"))
CONFIG_FILE = Path(os.getenv("BMS_CONFIG", "config.json"))
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
      "AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/145.0.0.0 Safari/537.36")

AVAIL = {"0": "SOLD OUT", "1": "ALMOST FULL", "2": "FILLING FAST",
         "3": "AVAILABLE"}
DATE_STYLE = {"date-selected": "BOOKABLE", "date-disabled": "NOT_OPEN",
              "date-default": "AVAILABLE"}
TIME_PERIODS = {"morning": (600, 1200), "afternoon": (1200, 1600),
                "evening": (1600, 1900), "night": (1900, 2400),
                "before9pm": (0, 2100)}
# slug -> (regionCode, slug, lat, lon, geohash)
REGION_MAP = {
    "chennai":    ("CHEN",   "chennai",    "13.056", "80.206", "tf3"),
    "mumbai":     ("MUMBAI", "mumbai",     "19.076", "72.878", "te7"),
    "delhi-ncr":  ("NCR",    "delhi-ncr",  "28.613", "77.209", "ttn"),
    "delhi":      ("NCR",    "delhi-ncr",  "28.613", "77.209", "ttn"),
    "bengaluru":  ("BANG",   "bengaluru",  "12.972", "77.594", "tdr"),
    "bangalore":  ("BANG",   "bengaluru",  "12.972", "77.594", "tdr"),
    "hyderabad":  ("HYD",    "hyderabad",  "17.385", "78.487", "tep"),
    "kolkata":    ("KOLK",   "kolkata",    "22.573", "88.364", "tun"),
    "pune":       ("PUNE",   "pune",       "18.520", "73.856", "te2"),
    "kochi":      ("KOCH",   "kochi",      "9.932",  "76.267", "t9z"),
}


class FetchError(Exception):
    def __init__(self, status, detail=""):
        self.status = status
        super().__init__(f"HTTP {status} {detail}".strip())


def parse_bms_url(url):
    parts = urllib.parse.urlparse(url).path.strip("/").split("/")
    out = {"event_code": None, "date_code": None, "region_slug": None}
    for p in parts:
        if re.match(r"^ET\d{8,}$", p):
            out["event_code"] = p
        elif re.match(r"^\d{8}$", p):
            out["date_code"] = p
    if "movies" in parts:
        i = parts.index("movies")
        if i + 1 < len(parts):
            out["region_slug"] = parts[i + 1]
    return out


def resolve_region(slug):
    key = (slug or "").lower().strip()
    if key in REGION_MAP:
        return REGION_MAP[key]
    return (key.upper()[:6], key, "0", "0", "")


def _headers(region_code, slug, lat, lon, geohash, referer_slug, event):
    return {
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": (f"https://in.bookmyshow.com/movies/{referer_slug}"
                    f"/buytickets/{event}/"),
        "sec-ch-ua": '"Chromium";v="145", "Not:A-Brand";v="99"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"macOS"',
        "x-app-code": "WEB",
        "x-region-code": region_code,
        "x-region-slug": slug,
        "x-geohash": geohash,
        "x-latitude": lat,
        "x-longitude": lon,
        "x-location-selection": "manual",
        "x-lsid": "",
    }


class Session:
    """One browser-ish session: visit the buy page first (cookies such
    as Cloudflare's __cf_bm), then call the JSON API in the same session.
    Uses curl_cffi impersonation when available, else stdlib urllib."""

    def __init__(self, proxy=""):
        self.proxy = proxy or os.getenv("BMS_PROXY", "")
        self._cj = None
        self._opener = None
        self._cc = None
        self._cache = {}
        self._warmed = set()
        try:
            from curl_cffi import requests as cc_requests
            self._cc = cc_requests.Session()
        except Exception:
            self._cc = None
        if self._cc is None:
            import http.cookiejar
            self._cj = http.cookiejar.CookieJar()
            handlers = [urllib.request.HTTPCookieProcessor(self._cj)]
            if self.proxy:
                handlers.append(urllib.request.ProxyHandler(
                    {"http": self.proxy, "https": self.proxy}))
            self._opener = urllib.request.build_opener(*handlers)

    @property
    def impersonating(self):
        return self._cc is not None

    def get(self, url, headers=None, params=None):
        """Return (status, body_bytes). Never raises for HTTP errors."""
        if params:
            url = url + "?" + urllib.parse.urlencode(params)
        if self._cc is not None:
            kw = {"headers": headers or {}, "timeout": 20,
                  "impersonate": "chrome"}
            if self.proxy:
                kw["proxies"] = {"http": self.proxy, "https": self.proxy}
            try:
                r = self._cc.get(url, **kw)
                return r.status_code, r.content
            except Exception as e:
                raise FetchError(0, str(e)) from e
        req = urllib.request.Request(url, headers=headers or {})
        try:
            with self._opener.open(req, timeout=20) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()
        except Exception as e:
            raise FetchError(0, str(e)) from e

    def warm_up(self, page_url, headers):
        """Best-effort page visit to collect cookies. Status ignored:
        the API call that follows is the real test."""
        if page_url in self._warmed:
            return
        self._warmed.add(page_url)
        plain = {k: v for k, v in headers.items() if not k.startswith("x-")}
        try:
            self.get(page_url, headers=plain)
        except FetchError:
            pass


RETRY_WAITS = (2, 5, 12)


def fetch_json(session, region, event, date_code, slug, referer_slug):
    """Fetch one API payload with retries. Raises FetchError after
    exhausting attempts so the caller can fail loudly."""
    region_code, rslug, lat, lon, geohash = region
    headers = _headers(region_code, rslug, lat, lon, geohash,
                       referer_slug, event)
    params = {"eventCode": event, "dateCode": date_code or "",
              "isDesktop": "true", "regionCode": region_code,
              "xLocationShared": "false", "memberId": "", "lsId": "",
              "subCode": "", "lat": lat, "lon": lon}
    cache = getattr(session, "_cache", None)
    key = (event, date_code or "")
    if cache is not None and key in cache:
        return cache[key]
    last = None
    for attempt in range(len(RETRY_WAITS) + 1):
        try:
            status, body = session.get(API_URL, headers=headers,
                                       params=params)
        except FetchError as e:
            last = e
            status, body = e.status, b""
        if status == 200:
            try:
                data = json.loads(body.decode("utf-8", "replace"))
                if cache is not None:
                    cache[key] = data
                return data
            except (ValueError, UnicodeDecodeError) as e:
                last = FetchError(200, f"bad JSON: {e}")
        else:
            last = FetchError(status, body[:120].decode("utf-8", "replace"))
        if attempt < len(RETRY_WAITS):
            time.sleep(RETRY_WAITS[attempt] + random.uniform(0, 1))
    raise last


# --- Parsers: payload shapes verified against the live API -------------

def parse_movie_info(data):
    info = {"name": "Unknown", "language": ""}
    d = data.get("data", {})
    for w in d.get("topStickyWidgets", []):
        if w.get("type") == "horizontal-text-list":
            for item in w.get("data", []):
                for row in item.get("leftText", {}).get("data", []):
                    for c in row.get("components", []):
                        if "•" in c.get("text", ""):
                            info["language"] = c["text"].strip()
    bs = d.get("bottomSheetData", {})
    for w in bs.get("format-selector", {}).get("widgets", []):
        if w.get("type") == "vertical-text-list":
            for row in w.get("data", []):
                if row.get("styleId") == "bottomsheet-subtitle":
                    info["name"] = row.get("text", info["name"])
    return info


def parse_dates(data):
    """[{date_code, status}] from the date strip; status is BOOKABLE,
    AVAILABLE or NOT_OPEN. Empty dateCode calls return the next ~7 days."""
    out = []
    for w in data.get("data", {}).get("topStickyWidgets", []):
        if w.get("type") != "horizontal-block-list":
            continue
        for item in w.get("data", []):
            if len(item.get("data", [])) >= 3:
                out.append({
                    "date_code": item.get("id", ""),
                    "status": DATE_STYLE.get(item.get("styleId", ""),
                                              "UNKNOWN"),
                })
    return out


def parse_shows(data):
    shows = []
    for w in data.get("data", {}).get("showtimeWidgets", []):
        if w.get("type") != "groupList":
            continue
        for g in w.get("data", []):
            if g.get("type") != "venueGroup":
                continue
            for card in g.get("data", []):
                if card.get("type") != "venue-card":
                    continue
                addl = card.get("additionalData", {})
                for st in card.get("showtimes", []):
                    sa = st.get("additionalData", {})
                    date_code = str(sa.get("showDateCode", "")
                                    or sa.get("dateCode", "")).strip()
                    if not date_code and re.match(
                            r"^\d{8}", sa.get("cutOffDateTime", "")):
                        date_code = sa["cutOffDateTime"][:8]
                    show = {
                        "venue_code": addl.get("venueCode", ""),
                        "venue_name": addl.get("venueName", "Unknown"),
                        "session_id": sa.get("sessionId", ""),
                        "date_code": date_code,
                        "time": st.get("title", ""),
                        "time_code": sa.get("showTimeCode", ""),
                        "screen_attr": (st.get("screenAttr", "")
                                        or sa.get("attributes", "")),
                        "categories": [
                            {"name": c.get("priceDesc", ""),
                             "price": str(c.get("curPrice", "0")),
                             "status": str(c.get("availStatus", ""))}
                            for c in sa.get("categories", [])],
                    }
                    shows.append(show)
    return shows


def filter_shows(shows, watch):
    kws = [k.lower() for k in watch.get("theatres", []) if k]
    langs = [l.upper() for l in watch.get("languages", []) if l]
    periods = [p.lower() for p in watch.get("times", []) if p]
    fmts = [f.upper() for f in watch.get("formats", []) if f]
    from_date = str(watch.get("from_date", "") or "")
    dates = set(watch.get("dates", []))
    out = []
    for s in shows:
        if kws and not any(k in s["venue_name"].lower() for k in kws):
            continue
        if langs and not any(l in s["screen_attr"].upper() for l in langs):
            continue
        if fmts and not any(f in s["screen_attr"].upper() for f in fmts):
            continue
        if from_date and s["date_code"] and s["date_code"] < from_date:
            continue
        if dates and s["date_code"] and s["date_code"] not in dates:
            continue
        if periods:
            try:
                tc = int(s["time_code"])
            except (ValueError, TypeError):
                tc = 0
            if not any(lo <= tc < hi for lo, hi in
                       (TIME_PERIODS[p] for p in periods
                        if p in TIME_PERIODS)):
                continue
        out.append(s)
    return out


# --- State ---------------------------------------------------------------
# {"watches": {name: {"dates": {code: status}, "shows": {key: {...}},
#                     "failures": int, "baseline_sent": bool}}}

def load_state():
    try:
        return json.loads(STATE_FILE.read_text())
    except (FileNotFoundError, ValueError):
        return {"watches": {}}


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=2, sort_keys=True))


def show_key(s, cat_name):
    return f"{s['venue_code']}|{s['session_id']}|{s['date_code']}|{cat_name}"


def shows_to_state(shows):
    out = {}
    for s in shows:
        for c in s["categories"]:
            out[show_key(s, c["name"])] = {
                "venue": s["venue_name"], "time": s["time"],
                "date": s["date_code"], "cat": c["name"],
                "price": c["price"], "status": c["status"]}
    return out


def detect_changes(old, new):
    changes = []
    for dc, status in new.get("dates", {}).items():
        if old.get("dates", {}).get(dc) == "NOT_OPEN" \
                and status in ("BOOKABLE", "AVAILABLE"):
            changes.append(f"DATE OPENED: {dc} ({status}) — book now")
    old_shows, new_shows = old.get("shows", {}), new.get("shows", {})
    for key in sorted(set(new_shows) - set(old_shows)):
        s = new_shows[key]
        lbl = AVAIL.get(s["status"], "UNKNOWN")
        changes.append(f"NEW SHOW: {s['venue']} {s['time']} [{s['date']}]"
                       f" — {s['cat']} Rs.{s['price']} ({lbl})")
    for key, s in new_shows.items():
        o = old_shows.get(key)
        if o and o["status"] == "0" and s["status"] != "0":
            lbl = AVAIL.get(s["status"], "UNKNOWN")
            changes.append(f"BACK ON SALE: {s['venue']} {s['time']}"
                           f" [{s['date']}] — {s['cat']} ({lbl})")
    return changes


# --- Notify: Telegram and/or ntfy push (no email) ------------------------

def _post(url, body, headers):
    req = urllib.request.Request(url, data=body, headers=headers,
                                 method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


def notify(title, text):
    """Send to every configured channel. Returns list of (channel, ok)."""
    results = []
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if token and chat:
        for i in range(0, max(len(text), 1), 4000):
            body = json.dumps({
                "chat_id": chat,
                "text": f"{title}\n{text[i:i + 4000]}",
                "disable_web_page_preview": True}).encode()
            status, resp = _post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                body, {"Content-Type": "application/json"})
            ok = status == 200
            results.append((f"telegram#{i // 4000}", ok))
            if not ok:
                print(f"  telegram failed HTTP {status}: {resp[:200]}")
                break
    topic = os.getenv("NTFY_TOPIC", "").strip()
    if topic:
        status, resp = _post(
            f"https://ntfy.sh/{urllib.parse.quote(topic)}",
            f"{title}\n{text}".encode(),
            {"Title": title.encode("utf-8", "ignore").decode("latin-1"),
             "Tags": "ticket"})
        ok = status == 200
        results.append(("ntfy", ok))
        if not ok:
            print(f"  ntfy failed HTTP {status}: {resp[:200]}")
    if not results:
        print(f"  [no notify channel configured] {title}\n{text}")
    return results


# --- One watch -----------------------------------------------------------

def run_watch(watch, session, old_entry, fetch=fetch_json,
              send=notify):
    """Check one watch. Returns (new_entry, outcome). Old shows for
    dates whose fetch failed are retained; a total fetch failure
    leaves the entry untouched except the failure counter."""
    label = watch.get("name") or watch.get("url", "?")
    parsed = parse_bms_url(watch["url"])
    event, slug = parsed["event_code"], parsed["region_slug"]
    region = resolve_region(slug)
    rc, rslug, lat, lon, gh = region
    session.warm_up(
        f"https://in.bookmyshow.com/movies/{slug}/buytickets/{event}/",
        _headers(rc, rslug, lat, lon, gh, slug, event))

    old = old_entry or {}
    first_seen = not old
    pinned = [str(d) for d in watch.get("dates", []) if d]

    discovery, disc_err = None, None
    try:
        discovery = fetch(session, region, event, "", slug, slug)
    except FetchError as e:
        disc_err = e
    if discovery is None and not pinned:
        entry = dict(old) if old else {"dates": {}, "shows": {}}
        entry["failures"] = old.get("failures", 0) + 1
        entry.setdefault("baseline_sent", False)
        if entry["failures"] == 1 or entry["failures"] % 25 == 0:
            send(f"BMS watcher FAILING: {label}",
                 f"{entry['failures']} consecutive check(s) failed.\n"
                 f"Last error: {disc_err}\n"
                 "Likely cause: BookMyShow is blocking this runner's "
                 "IP (HTTP 403). The job now fails loudly instead of "
                 "silently looking green.")
        return entry, {"total_failure": True, "degraded": False,
                       "changes": [], "notify_failed": False,
                       "error": str(disc_err)}

    dates_map = {d["date_code"]: d["status"]
                 for d in parse_dates(discovery)} if discovery else {}
    from_date = str(watch.get("from_date", "") or "")
    if from_date:
        dates_map = {k: v for k, v in dates_map.items() if k >= from_date}
        pinned = [d for d in pinned if d >= from_date]
    show_dates = pinned or [c for c, s in dates_map.items()
                            if s != "NOT_OPEN"]
    shows, failed_dates = [], set()
    for dc in show_dates:
        try:
            payload = fetch(session, region, event, dc, slug, slug)
            shows.extend(parse_shows(payload))
        except FetchError:
            failed_dates.add(dc)
    movie = parse_movie_info(discovery) if discovery else \
        {"name": label, "language": ""}
    filtered = filter_shows(shows, watch)

    new_shows = {k: v for k, v in old.get("shows", {}).items()
                 if v.get("date") in failed_dates}
    new_shows.update(shows_to_state(filtered))
    entry = {"dates": dates_map or old.get("dates", {}),
             "shows": new_shows, "failures": 0,
             "baseline_sent": old.get("baseline_sent", False)}
    changes = [] if first_seen else detect_changes(old, entry)
    outcome = {"total_failure": False, "degraded": bool(failed_dates),
               "changes": changes, "notify_failed": False,
               "movie": movie, "dates": dates_map,
               "shows": len(filtered)}
    print(f"  {movie['name']} {movie['language']} — "
          f"dates={dates_map or '(pinned)'} shows={len(filtered)}"
          + (f" DEGRADED failed_dates={sorted(failed_dates)}"
             if failed_dates else ""))
    text = ""
    if changes:
        text = "\n".join(changes) + f"\nBook: {watch['url']}"
    if not entry["baseline_sent"]:
        open_dates = [c for c, s in dates_map.items()
                      if s != "NOT_OPEN"]
        base = (f"Watching {movie['name']} ({label}). "
                f"Booking open for {open_dates or 'no dates yet'}; "
                f"{len(filtered)} show(s) visible. "
                "You will get a push the moment a date opens.")
        text = (base + "\n" + text).strip()
    if old.get("failures", 0) >= 2:
        text = (f"Recovered after {old['failures']} failed check(s).\n"
                + text).strip()
    if text:
        results = send(f"BMS: {movie['name']}", text)
        entry["baseline_sent"] = True
        if results and not any(ok for _, ok in results):
            outcome["notify_failed"] = True
    return entry, outcome


def main():
    try:
        config = json.loads(CONFIG_FILE.read_text())
    except (FileNotFoundError, ValueError) as e:
        print(f"Config error: {e}")
        return 2
    watches = config.get("watches", [])
    if not watches:
        print("Config error: no watches in config.json")
        return 2
    for w in watches:
        p = parse_bms_url(w.get("url", ""))
        if not p["event_code"] or not p["region_slug"]:
            print(f"Config error: bad BMS URL in watch {w.get('name')!r}")
            return 2

    session = Session()
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] BMS watcher — "
          f"{len(watches)} watch(es), fetcher="
          + ("curl_cffi/chrome" if session.impersonating else "urllib")
          + (f", proxy={session.proxy.split('@')[-1]}"
             if session.proxy else ""))
    state = load_state()
    state.setdefault("watches", {})
    outcomes = []
    for watch in watches:
        name = watch.get("name") or parse_bms_url(watch["url"])["event_code"]
        entry, outcome = run_watch(watch, session,
                                   state["watches"].get(name))
        state["watches"][name] = entry
        outcome["name"] = name
        outcomes.append(outcome)
        if outcome["total_failure"]:
            print(f"  !! {name}: TOTAL FAILURE {outcome['error']}")
        if outcome.get("degraded"):
            print("::warning::partial fetch failure; kept old shows "
                  "for failed dates")
    save_state(state)
    if outcomes and all(o["total_failure"] for o in outcomes):
        print("RESULT: FAILED — every watch was blocked/unreachable. "
              "State preserved; see failure push.")
        return 3
    if any(o["notify_failed"] for o in outcomes):
        print("RESULT: FAILED — change detected but every notify "
              "channel failed.")
        return 4
    print("RESULT: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())




