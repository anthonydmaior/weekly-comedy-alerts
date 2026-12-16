#!/usr/bin/env python3
"""
Weekly stand-up comedy digest for Philadelphia + New Jersey.

Pulls events from the Ticketmaster Discovery API and (optionally) SeatGeek,
dedupes them, groups by date, saves an HTML file, and emails it to you.

Setup:
  pip install requests
  Set environment variables (see CONFIG below), then run:
      python comedy_digest.py
  Schedule it weekly with cron / Task Scheduler / GitHub Actions.
"""

import html
import os
import re
import smtplib
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

import requests

# ----------------------------- CONFIG ---------------------------------------
TICKETMASTER_KEY = os.getenv("TICKETMASTER_API_KEY", "")  # free: developer.ticketmaster.com
SEATGEEK_CLIENT_ID = os.getenv("SEATGEEK_CLIENT_ID", "")  # optional, free: seatgeek.com/build

SMTP_HOST = os.getenv("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER", "")          # your email address
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")  # Gmail: use an App Password
EMAIL_TO = os.getenv("EMAIL_TO", SMTP_USER)

DAYS_AHEAD = int(os.getenv("DAYS_AHEAD", "14"))
RADIUS_MILES = int(os.getenv("RADIUS_MILES", "30"))
ALLOWED_STATES = {"PA", "NJ"}

# Search centers, so coverage reaches across PA and NJ (lat, lon)
CENTERS = {
    "Philadelphia": (39.9526, -75.1652),
    "Camden / South Jersey": (39.9259, -75.1196),
    "Trenton / Princeton": (40.2171, -74.7429),
    "Central Jersey (New Brunswick)": (40.4862, -74.4518),
    "North Jersey (Newark)": (40.7357, -74.1724),
    "Atlantic City": (39.3643, -74.4229),
}

OUTPUT_HTML = os.getenv("OUTPUT_HTML", "comedy_digest.html")

# Extra websites to check. Add as many as you like.
#   type "seatengine": sites "Powered by Seat Engine" (Helium, Stress Factory, many clubs)
#   type "punchline":  Live Nation club sites like punchlinephilly.com
#   type "jsonld":     page embeds schema.org Event data (try this for other sites)
#   type "ics":        URL is a calendar feed (.ics)
# "city"/"state" are used when the page doesn't give a venue address.
# These are starting points: confirm each URL works for you, then add your own.
SITES = [
    {"name": "Helium Comedy Club (Philadelphia)", "type": "seatengine",
     "url": "https://philadelphia.heliumcomedy.com/home", "city": "Philadelphia", "state": "PA"},
    {"name": "Punch Line Philly", "type": "punchline",
     "url": "https://www.punchlinephilly.com", "city": "Philadelphia", "state": "PA"},
    {"name": "Stress Factory (New Brunswick)", "type": "seatengine",
     "url": "https://newbrunswick.stressfactory.com", "city": "New Brunswick", "state": "NJ"},
    # {"name": "Example ICS feed", "type": "ics",
    #  "url": "https://example.com/calendar.ics", "city": "Cherry Hill", "state": "NJ"},
]
SITE_TIMEZONE = "America/New_York"
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
SITE_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}
# -----------------------------------------------------------------------------


def window():
    start = datetime.now(timezone.utc)
    end = start + timedelta(days=DAYS_AHEAD)
    return start, end


def fetch_ticketmaster():
    if not TICKETMASTER_KEY:
        print("Ticketmaster key missing; skipping.", file=sys.stderr)
        return []
    start, end = window()
    events = []
    for name, (lat, lon) in CENTERS.items():
        page = 0
        while True:
            params = {
                "apikey": TICKETMASTER_KEY,
                "classificationName": "comedy",
                "latlong": f"{lat},{lon}",
                "radius": RADIUS_MILES,
                "unit": "miles",
                "startDateTime": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "endDateTime": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "sort": "date,asc",
                "size": 100,
                "page": page,
            }
            try:
                r = requests.get(
                    "https://app.ticketmaster.com/discovery/v2/events.json",
                    params=params, timeout=30,
                )
                r.raise_for_status()
            except requests.RequestException as e:
                print(f"Ticketmaster error ({name}): {e}", file=sys.stderr)
                break
            data = r.json()
            for ev in data.get("_embedded", {}).get("events", []):
                venue = (ev.get("_embedded", {}).get("venues") or [{}])[0]
                state = venue.get("state", {}).get("stateCode", "")
                if state not in ALLOWED_STATES:
                    continue
                dates = ev.get("dates", {}).get("start", {})
                dt = parse_dt(dates.get("dateTime"), dates.get("localDate"), dates.get("localTime"))
                if not dt:
                    continue
                events.append({
                    "title": ev.get("name", "Untitled"),
                    "datetime": dt,
                    "time_known": bool(dates.get("localTime")),
                    "venue": venue.get("name", "Unknown venue"),
                    "city": venue.get("city", {}).get("name", ""),
                    "state": state,
                    "url": ev.get("url", ""),
                    "source": "Ticketmaster",
                    "image": next((i["url"] for i in sorted(ev.get("images", []),
                                   key=lambda i: -i.get("width", 0))[:1]), ""),
                })
            pages = data.get("page", {})
            page += 1
            if page >= pages.get("totalPages", 1) or page >= 5:
                break
    return events


def fetch_seatgeek():
    if not SEATGEEK_CLIENT_ID:
        return []
    start, end = window()
    events = []
    for name, (lat, lon) in CENTERS.items():
        params = {
            "client_id": SEATGEEK_CLIENT_ID,
            "taxonomies.name": "comedy",
            "lat": lat,
            "lon": lon,
            "range": f"{RADIUS_MILES}mi",
            "datetime_utc.gte": start.strftime("%Y-%m-%dT%H:%M:%S"),
            "datetime_utc.lte": end.strftime("%Y-%m-%dT%H:%M:%S"),
            "per_page": 100,
            "sort": "datetime_local.asc",
        }
        try:
            r = requests.get("https://api.seatgeek.com/2/events", params=params, timeout=30)
            r.raise_for_status()
        except requests.RequestException as e:
            print(f"SeatGeek error ({name}): {e}", file=sys.stderr)
            continue
        for ev in r.json().get("events", []):
            venue = ev.get("venue", {})
            state = venue.get("state", "")
            if state not in ALLOWED_STATES:
                continue
            try:
                dt = datetime.fromisoformat(ev["datetime_local"])
            except (KeyError, ValueError):
                continue
            events.append({
                "title": ev.get("title", "Untitled"),
                "datetime": dt,
                "time_known": not ev.get("time_tbd", False),
                "venue": venue.get("name", "Unknown venue"),
                "city": venue.get("city", ""),
                "state": state,
                "url": ev.get("url", ""),
                "source": "SeatGeek",
                "image": ((ev.get("performers") or [{}])[0].get("image") or ""),
            })
    print(f"SeatGeek: {len(events)} events found (before removing duplicates)", file=sys.stderr)
    return events


def to_local_naive(dt):
    """Convert aware datetimes to local naive; leave naive ones alone."""
    if dt.tzinfo is None:
        return dt
    from zoneinfo import ZoneInfo
    return dt.astimezone(ZoneInfo(SITE_TIMEZONE)).replace(tzinfo=None)


def walk_jsonld(node):
    """Yield every dict in a JSON-LD structure."""
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from walk_jsonld(v)
    elif isinstance(node, list):
        for v in node:
            yield from walk_jsonld(v)


def parse_jsonld_events(page_html, site):
    import json
    events = []
    blocks = re.findall(
        r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        page_html, flags=re.S | re.I,
    )
    for block in blocks:
        try:
            data = json.loads(block.strip())
        except ValueError:
            continue
        for obj in walk_jsonld(data):
            types = obj.get("@type", "")
            types = types if isinstance(types, list) else [types]
            if not any("Event" in str(t) for t in types) or "startDate" not in obj:
                continue
            raw = str(obj["startDate"]).replace("Z", "+00:00")
            try:
                dt = to_local_naive(datetime.fromisoformat(raw))
            except ValueError:
                continue
            loc = obj.get("location") or {}
            loc = loc[0] if isinstance(loc, list) and loc else loc
            addr = loc.get("address", {}) if isinstance(loc, dict) else {}
            addr = addr if isinstance(addr, dict) else {}
            events.append({
                "title": html.unescape(str(obj.get("name", "Untitled"))),
                "datetime": dt,
                "time_known": "T" in raw and not raw.endswith("T00:00:00"),
                "venue": (loc.get("name") if isinstance(loc, dict) else None) or site["name"],
                "city": addr.get("addressLocality") or site.get("city", ""),
                "state": addr.get("addressRegion") or site.get("state", ""),
                "url": obj.get("url") or site["url"],
                "source": site["name"],
                "image": (obj.get("image") if isinstance(obj.get("image"), str)
                          else (obj.get("image") or [""])[0] if isinstance(obj.get("image"), list)
                          else (obj.get("image") or {}).get("url", "")) or "",
            })
    return events


def parse_ics_events(text, site):
    events = []
    text = re.sub(r"\r?\n[ \t]", "", text)  # unfold wrapped lines
    for block in re.findall(r"BEGIN:VEVENT(.*?)END:VEVENT", text, flags=re.S):
        fields = {}
        for line in block.strip().splitlines():
            if ":" in line:
                key, val = line.split(":", 1)
                fields[key.split(";")[0].upper()] = val.strip()
        raw = fields.get("DTSTART", "")
        try:
            if raw.endswith("Z"):
                dt = to_local_naive(datetime.strptime(raw, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc))
                known = True
            elif "T" in raw:
                dt, known = datetime.strptime(raw, "%Y%m%dT%H%M%S"), True
            else:
                dt, known = datetime.strptime(raw, "%Y%m%d"), False
        except ValueError:
            continue
        events.append({
            "title": fields.get("SUMMARY", "Untitled").replace("\\,", ","),
            "datetime": dt,
            "time_known": known,
            "venue": fields.get("LOCATION", site["name"]).replace("\\,", ","),
            "city": site.get("city", ""),
            "state": site.get("state", ""),
            "url": fields.get("URL", site["url"]),
            "source": site["name"],
        })
    return events


MONTHS = {m: i for i, m in enumerate(
    ["January", "February", "March", "April", "May", "June", "July",
     "August", "September", "October", "November", "December"], 1)}
MON_ABBR = {k[:3]: v for k, v in MONTHS.items()}


def infer_year(month, day):
    """Pick the year that puts this month/day closest to the future."""
    today = datetime.now().date()
    for year in (today.year, today.year + 1):
        try:
            d = datetime(year, month, day).date()
        except ValueError:
            return None
        if d >= today - timedelta(days=30):
            return year
    return today.year


def strip_tags(s):
    return html.unescape(re.sub(r"<[^>]+>", " ", s)).strip()


def find_image(fragment, base=""):
    """Return the first usable image URL inside an HTML fragment, or ''."""
    m = re.search(r'<img[^>]+?(?:data-src|data-lazy-src|src)=["\']([^"\']+)["\']', fragment, re.I)
    if not m:
        return ""
    src = html.unescape(m.group(1))
    if src.startswith("data:"):
        return ""
    if src.startswith("//"):
        return "https:" + src
    if src.startswith("/"):
        return base + src
    return src


def parse_seatengine_events(page_html, site):
    """Seat Engine pages: link to /events/ID, then a date like 'December 13 - December 16'."""
    base = site["url"].split("/", 3)[:3]
    base = "/".join(base)
    month_re = "|".join(MONTHS)
    date_re = rf"({month_re}) (\d{{1,2}})(?:\s*-\s*({month_re}) (\d{{1,2}}))?"
    token = re.compile(
        r'<a[^>]+href="([^"]*?/events/(\d+))"[^>]*>(.*?)</a>'
        rf'|>\s*{date_re}\s*<',
        re.S,
    )
    events, current = [], None
    images = {}
    for m in token.finditer(page_html):
        if m.group(2):  # an event link
            img = find_image(m.group(3), base)
            if img:
                images.setdefault(m.group(2), img)
            title = strip_tags(m.group(3))
            if title:
                current = (title, m.group(1), m.group(2))
            continue
        if not current:
            continue
        m1, d1, m2, d2 = MONTHS[m.group(4)], int(m.group(5)), m.group(6), m.group(7)
        y1 = infer_year(m1, d1)
        if not y1:
            continue
        start_d = datetime(y1, m1, d1)
        end_d = start_d
        if m2:
            m2n = MONTHS[m2]
            end_d = datetime(infer_year(m2n, int(d2)) or y1, m2n, int(d2))
            if end_d < start_d:
                end_d = end_d.replace(year=end_d.year + 1)
        title, url, event_id = current
        if url.startswith("/"):
            url = base + url
        day = start_d
        while day <= end_d and (day - start_d).days < 14:
            events.append({
                "title": title, "datetime": day, "time_known": False,
                "venue": site["name"], "city": site.get("city", ""),
                "state": site.get("state", ""), "url": url, "source": site["name"],
                "image": "", "_id": event_id,
            })
            day += timedelta(days=1)
        current = None
    for e in events:  # attach photos (an event's image may come from an earlier link)
        e["image"] = images.get(e.pop("_id", ""), "")
    return events


def parse_punchline_events(page_html, site):
    """Live Nation club pages: title, 'Wed Jan 27, 2027', ..., '7:00PM | Room'."""
    text = re.sub(r"(?is)<(script|style).*?</\1>", " ", page_html)
    text = re.sub(r"(?i)<a[^>]+href=\"([^\"]*ticketmaster[^\"]*)\"[^>]*>", r"\n@@\1@@\n", text)
    text = re.sub(r"<[^>]+>", "\n", text)
    lines = [html.unescape(l).strip() for l in text.splitlines() if l.strip()]
    date_pat = re.compile(r"^(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun) ([A-Z][a-z]{2}) (\d{1,2}), (\d{4})$")
    time_pat = re.compile(r"^(\d{1,2}:\d{2}\s?[AP]M)\s*\|\s*(.+)$", re.I)
    events = []
    for i, line in enumerate(lines):
        dm = date_pat.match(line)
        if not dm or i == 0:
            continue
        title = lines[i - 1]
        if title.startswith("@@") or date_pat.match(title):
            continue
        month = MON_ABBR.get(dm.group(1))
        if not month:
            continue
        url, when, room = site["url"], None, ""
        for nxt in lines[i + 1:i + 14]:
            if nxt.startswith("@@") and nxt.endswith("@@"):
                url = nxt.strip("@")
            tm = time_pat.match(nxt)
            if tm:
                when, room = tm.group(1).replace(" ", "").upper(), tm.group(2)
                break
        day = datetime(int(dm.group(3)), month, int(dm.group(2)))
        if when:
            day = datetime.strptime(f"{day:%Y-%m-%d} {when}", "%Y-%m-%d %I:%M%p")
        events.append({
            "title": title, "datetime": day, "time_known": bool(when),
            "venue": f"{site['name']} ({room})" if room else site["name"],
            "city": site.get("city", ""), "state": site.get("state", ""),
            "url": url, "source": site["name"],
        })
    return events


FAILED_SITES = []  # (name, url) of sites that could not be checked


def get_with_retry(url, tries=4):
    """GET with pauses between attempts when a site says 'slow down' (429/503)."""
    import time
    last = None
    for attempt in range(tries):
        r = requests.get(url, headers=SITE_HEADERS, timeout=30)
        if r.status_code not in (429, 503):
            r.raise_for_status()
            return r
        last = r
        time.sleep(5 * (attempt + 1) ** 2)  # 5s, 20s, 45s, 80s
    last.raise_for_status()


def fetch_sites():
    start, end = window()
    start_n = start.astimezone().replace(tzinfo=None) - timedelta(hours=3)
    end_n = end.astimezone().replace(tzinfo=None)
    events = []
    for site in SITES:
        try:
            r = get_with_retry(site["url"])
        except requests.RequestException as e:
            print(f"Site error ({site['name']}): {e}", file=sys.stderr)
            FAILED_SITES.append((site["name"], site["url"]))
            continue
        if site["type"] == "ics":
            found = parse_ics_events(r.text, site)
        elif site["type"] == "seatengine":
            found = parse_seatengine_events(r.text, site)
        elif site["type"] == "punchline":
            found = parse_punchline_events(r.text, site)
        else:
            found = parse_jsonld_events(r.text, site)
        found = [e for e in found if start_n <= e["datetime"] <= end_n]
        with_photos = sum(1 for e in found if e.get("image"))
        print(f"{site['name']}: {len(found)} events in window, {with_photos} with photos",
              file=sys.stderr)
        events.extend(found)
    return events


def parse_dt(utc_str, local_date, local_time):
    """Return a naive local datetime."""
    if local_date:
        try:
            return datetime.strptime(f"{local_date} {local_time or '00:00:00'}", "%Y-%m-%d %H:%M:%S")
        except ValueError:
            pass
    return None


def norm(s):
    return re.sub(r"[^a-z0-9]", "", s.lower())


def dedupe(events):
    seen, out = set(), []
    for e in sorted(events, key=lambda x: x["datetime"]):
        key = (e["datetime"].date(), norm(e["venue"])[:12], norm(e["title"])[:15])
        if key in seen:
            continue
        seen.add(key)
        out.append(e)
    return out


def fmt_time(e):
    if not e.get("time_known"):
        return "Time TBA"
    return e["datetime"].strftime("%I:%M %p").lstrip("0")


def build_html(events):
    start, end = window()
    by_day = defaultdict(list)
    for e in events:
        by_day[e["datetime"].date()].append(e)

    maroon, cream = "#7a1f2b", "#fbf6ee"
    esc = html.escape
    out = [
        "<!DOCTYPE html><html><body style='margin:0;padding:0;background:#efeae2;'>",
        "<table role='presentation' width='100%' cellpadding='0' cellspacing='0' "
        "style='background:#efeae2;'><tr><td align='center' style='padding:20px 10px;'>",
        "<table role='presentation' width='640' cellpadding='0' cellspacing='0' "
        f"style='max-width:640px;width:100%;background:{cream};border-radius:8px;overflow:hidden;"
        "font-family:Georgia,\"Times New Roman\",serif;color:#2b2b2b;'>",
        # header
        f"<tr><td style='background:{maroon};padding:28px 24px;text-align:center;'>"
        "<div style='color:#f3d9a4;font-size:12px;letter-spacing:3px;"
        "font-family:Arial,sans-serif;'>THE WEEKLY</div>"
        "<div style='color:#ffffff;font-size:30px;font-weight:bold;margin:6px 0;'>"
        "Philly &amp; Jersey Comedy Report</div>"
        f"<div style='color:#f3d9a4;font-size:14px;font-family:Arial,sans-serif;'>"
        f"{start:%B %d} &ndash; {end:%B %d, %Y} &middot; {len(events)} shows</div>"
        "</td></tr>",
    ]
    if not events:
        out.append("<tr><td style='padding:24px;font-family:Arial,sans-serif;'>"
                   "No shows found this period.</td></tr>")
    for day in sorted(by_day):
        out.append(
            f"<tr><td style='padding:22px 24px 6px;'>"
            f"<div style='font-size:20px;font-weight:bold;color:{maroon};"
            f"border-bottom:2px solid {maroon};padding-bottom:6px;'>"
            f"{day:%A, %B %d}</div></td></tr>"
        )
        for e in by_day[day]:
            city = "" if e["city"] and e["city"].lower() in e["venue"].lower() else e["city"]
            where = ", ".join(x for x in (e["venue"], city, e["state"]) if x)
            img = (f"<td width='120' valign='top' style='padding-right:14px;'>"
                   f"<img src='{esc(e['image'])}' width='120' alt='{esc(e['title'])}' "
                   f"style='display:block;width:120px;max-width:120px;height:auto;border-radius:6px;'>"
                   f"</td>") if e.get("image") else ""
            button = (f"<a href='{esc(e['url'])}' style='display:inline-block;margin-top:8px;"
                      f"background:{maroon};color:#ffffff;text-decoration:none;padding:7px 14px;"
                      f"border-radius:4px;font-size:13px;font-family:Arial,sans-serif;'>"
                      f"Get tickets</a>") if e.get("url") else ""
            out.append(
                "<tr><td style='padding:10px 24px;'>"
                "<table role='presentation' width='100%' cellpadding='0' cellspacing='0' "
                "style='background:#ffffff;border:1px solid #e6dccb;border-radius:6px;'>"
                f"<tr><td style='padding:12px;'><table role='presentation' width='100%' "
                f"cellpadding='0' cellspacing='0'><tr>{img}"
                f"<td valign='top'><div style='font-size:17px;font-weight:bold;'>{esc(e['title'])}</div>"
                f"<div style='font-size:13px;color:#555;font-family:Arial,sans-serif;margin-top:4px;'>"
                f"{fmt_time(e)} &middot; {esc(where)}</div>{button}</td></tr></table></td></tr>"
                "</table></td></tr>"
            )
    if FAILED_SITES:
        links = ", ".join(f"<a href='{esc(u)}' style='color:{maroon};'>{esc(n)}</a>"
                          for n, u in FAILED_SITES)
        out.append(
            "<tr><td style='padding:16px 24px;'><div style='background:#fff6e5;padding:10px;"
            "border-radius:4px;font-size:13px;font-family:Arial,sans-serif;'>"
            f"Couldn&rsquo;t check these venues automatically this week, so their shows aren&rsquo;t "
            f"listed above: {links}</div></td></tr>"
        )
    out.append(
        f"<tr><td style='background:#2b2b2b;color:#bbb;padding:16px 24px;font-size:12px;"
        "text-align:center;font-family:Arial,sans-serif;'>Compiled automatically from venue "
        "websites and ticketing sites. Always confirm dates and times with the venue before you go."
        "</td></tr></table></td></tr></table></body></html>"
    )
    return "\n".join(out)


def send_email(html_body, count):
    if not (SMTP_USER and SMTP_PASSWORD and EMAIL_TO):
        print("Email not configured; HTML file saved only.", file=sys.stderr)
        return
    msg = MIMEMultipart("alternative")
    msg["Subject"] = f"Comedy this week in Philly & NJ ({count} shows)"
    msg["From"] = SMTP_USER
    msg["To"] = EMAIL_TO
    msg.attach(MIMEText(html_body, "html"))
    with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as s:
        s.starttls()
        s.login(SMTP_USER, SMTP_PASSWORD)
        s.send_message(msg)
    print(f"Emailed digest to {EMAIL_TO}")


def main():
    events = dedupe(fetch_ticketmaster() + fetch_seatgeek() + fetch_sites())
    body = build_html(events)
    with open(OUTPUT_HTML, "w", encoding="utf-8") as f:
        f.write(body)
    print(f"Found {len(events)} shows; saved to {OUTPUT_HTML}")
    send_email(body, len(events))


if __name__ == "__main__":
    main()
