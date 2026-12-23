"""Send one Telegram summary per check of new and reopened software or data internships and new
grad roles on SimplifyJobs."""

import html
import json
import os
import re
import sys
import time
import urllib.request
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

LISTINGS_URL = (
    "https://raw.githubusercontent.com/SimplifyJobs/Summer2027-Internships/"
    "dev/.github/scripts/listings.json"
)
NEW_GRAD_LISTINGS_URL = (
    "https://raw.githubusercontent.com/SimplifyJobs/New-Grad-Positions/"
    "dev/.github/scripts/listings.json"
)
CATEGORIES = (
    "Software",
    "Software Engineering",
    "AI/ML/Data",
    "Data Science, AI & Machine Learning",
)
SUMMER_TERM = "Summer 2027"
OFF_SEASONS = ("Fall", "Winter", "Spring")
TIMEZONE = ZoneInfo("America/Chicago")
README_URL = "https://github.com/SimplifyJobs/Summer2027-Internships"
NEW_GRAD_README_URL = "https://github.com/SimplifyJobs/New-Grad-Positions"
SUMMARY_MAX_LINES = 40
# Telegram rejects messages whose visible text (links not counted) is over 4096 characters;
# leave room for the closing lines.
SUMMARY_MAX_CHARS = 3800
JOB_PAGE_URL = "https://simplify.jobs/p/{}"
# Listings whose pay is listed must reach this, in USD per year, at PAY_PERCENTILE of the way
# from the bottom of their range to the top. Listings with no pay listed are still sent.
MIN_YEARLY_PAY = 80_000
PAY_PERCENTILE = 0.4
HOURS_PER_YEAR = 2080
# Simplify uses salary_period 1 for hourly. When the period is missing, an amount above this
# is taken to be yearly and anything at or below it hourly.
YEARLY_AMOUNT_FLOOR = 1000
# Approximate rates to USD, only used to compare against MIN_YEARLY_PAY. Pay in any other
# currency counts as not listed.
USD_RATES = {"USD": 1.0, "CAD": 0.72, "GBP": 1.33, "EUR": 1.15}
HERE = os.path.dirname(os.path.abspath(__file__))
# Each list keeps its own seen and closed files, so adding a list seeds it without notifying.
# New grad listings have no terms, so only internships are checked against them.
FEEDS = (
    {
        "name": "internships",
        "label": "Internships",
        "tag": "Internship",
        "listings_url": LISTINGS_URL,
        "readme_url": README_URL,
        "seen_path": os.path.join(HERE, "seen.json"),
        "closed_path": os.path.join(HERE, "closed.json"),
        "check_terms": True,
    },
    {
        "name": "new grad",
        "label": "Full-Time",
        "tag": "Full-Time",
        "listings_url": NEW_GRAD_LISTINGS_URL,
        "readme_url": NEW_GRAD_README_URL,
        "seen_path": os.path.join(HERE, "seen-new-grad.json"),
        "closed_path": os.path.join(HERE, "closed-new-grad.json"),
        "check_terms": False,
    },
)


def fetch_listings(url=LISTINGS_URL):
    req = urllib.request.Request(url, headers={"User-Agent": "simplify-swe-watcher"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.load(resp)


def fetch_pay(listing):
    """Yearly USD (low, high, currency) from the listing's Simplify page, or None if not listed."""
    req = urllib.request.Request(
        JOB_PAGE_URL.format(listing["id"]), headers={"User-Agent": "Mozilla/5.0"}
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            page = resp.read().decode("utf-8", errors="replace")
        match = re.search(
            r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', page, re.S
        )
        job = json.loads(match.group(1))["props"]["pageProps"]["jobPosting"]
    except Exception as e:
        print(f"Could not read pay for {listing.get('id')}: {e}", file=sys.stderr)
        return None
    low, high = job.get("min_salary"), job.get("max_salary")
    currency = job.get("currency_type") or "USD"
    if (low is None and high is None) or currency not in USD_RATES:
        return None
    low, high = float(low if low is not None else high), float(high if high is not None else low)
    hourly = job.get("salary_period") == 1 or (
        job.get("salary_period") is None and high <= YEARLY_AMOUNT_FLOOR
    )
    scale = (HOURS_PER_YEAR if hourly else 1) * USD_RATES[currency]
    return low * scale, high * scale, currency


def pay_ok(pay):
    if pay is None:
        return True
    low, high, _ = pay
    return low + PAY_PERCENTILE * (high - low) >= MIN_YEARLY_PAY


def pay_text(pay):
    """Like "~$56K to $104K/yr", with the original currency noted when it was converted."""
    if pay is None:
        return "Pay not listed"
    low, high, currency = pay
    low_k, high_k = round(low / 1000), round(high / 1000)
    text = f"~${low_k}K/yr" if low_k == high_k else f"~${low_k}K to ${high_k}K/yr"
    return text if currency == "USD" else f"{text} (from {currency})"


def off_season_terms(listing):
    return [t for t in listing.get("terms") or [] if t.startswith(OFF_SEASONS)]


def is_graduate_only(listing):
    """Same rule Simplify uses for the graduation cap marker in its README."""
    degrees = [d.lower() for d in listing.get("degrees") or []]
    if any(d in ("master's", "phd", "mba") for d in degrees) and not any(
        d in ("bachelor's", "associate's") for d in degrees
    ):
        return True
    title = (listing.get("title") or "").lower()
    return any(
        term in title
        for term in ("master's", "masters", "master", "mba", "phd", "ph.d", "doctorate", "doctoral")
    )


def in_scope(listing, check_terms=True):
    """Category and term match, whether or not the listing is currently open."""
    return (
        listing.get("category") in CATEGORIES
        and listing.get("is_visible") is True
        and not is_graduate_only(listing)
        and (
            not check_terms
            or SUMMER_TERM in (listing.get("terms") or [])
            or bool(off_season_terms(listing))
        )
    )


def matches(listing, check_terms=True):
    return in_scope(listing, check_terms) and listing.get("active") is True


def posted_at(listing):
    """Return (time, date) in US Central, like ("2:14PM", "November 27th"), or (None, date) for
    date only listings. The year is added when it is not the current year.

    Simplify stores date only listings as exactly midnight UTC, so those keep their UTC date
    rather than shifting to the previous evening.
    """
    ts = listing.get("date_posted")
    if not ts:
        return None, "date unknown"
    date_only = ts % 86400 == 0
    day = datetime.fromtimestamp(ts, timezone.utc if date_only else TIMEZONE)
    suffix = "th" if 11 <= day.day <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(day.day % 10, "th")
    date = f"{day:%B} {day.day}{suffix}"
    if day.year != datetime.now(TIMEZONE).year:
        date += f", {day.year}"
    return (None if date_only else day.strftime("%I:%M%p").lstrip("0")), date


def send_message(token, chat_id, text):
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "link_preview_options": {"is_disabled": True},
    }
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        resp.read()


def summary_line(listing, pay, tag=None):
    """Company linked to the posting, then the time posted, pay and date, then the tag in
    parentheses when one is given."""
    company = listing.get("company_name") or "Unknown company"
    clock, date = posted_at(listing)
    details = f" @ {clock}, " if clock else ", "
    details += f"{pay_text(pay)}, {date}"
    if tag:
        details += f" ({tag})"
    url = html.escape(listing.get("url") or "", quote=True)
    return f'<a href="{url}">{html.escape(company)}</a>{html.escape(details)}', len(company + details)


def summary(sections, pays, tags=None):
    """One message for sections of (label, listings, README URL or None), trimmed to fit
    Telegram. It opens with one count line per section, like "Full-Time: 1" then
    "Internships: 2" on the next line, every section shown even at 0. Then each section that
    has listings follows, after a blank line, as its name on one line and its listing lines
    below, newest first.
    None is returned when every section is empty, so a check that finds nothing sends nothing.
    tags maps a listing ID to text shown after its line, used to mark which list a reopened
    listing came from."""
    if not any(listings for _, listings, _ in sections):
        return None
    tags = tags or {}
    counts = [f"{label}: {len(listings)}" for label, listings, _ in sections]
    lines = [f"<b>{html.escape(c)}</b>" for c in counts] + [""]
    length = sum(len(c) + 1 for c in counts) + 1
    shown_total = 0
    for label, listings, readme_url in sections:
        if not listings:
            continue
        listings = sorted(listings, key=lambda l: l.get("date_posted") or 0, reverse=True)
        if lines[-1]:
            lines.append("")
        lines.append(f"<b>{html.escape(label)}</b>")
        length += len(label) + 2
        shown = 0
        for listing in listings:
            if shown_total >= SUMMARY_MAX_LINES:
                break
            line, visible = summary_line(
                listing, pays[str(listing["id"])], tags.get(str(listing["id"]))
            )
            if length + visible + 1 > SUMMARY_MAX_CHARS:
                break
            lines.append(line)
            length += visible + 1
            shown += 1
            shown_total += 1
        if shown < len(listings):
            more = f"...and {len(listings) - shown} more {label.lower()}"
            if readme_url:
                lines.append(f'{html.escape(more)} on <a href="{readme_url}">Simplify\'s list</a>')
                more += " on Simplify's list"
            else:
                lines.append(html.escape(more))
            length += len(more) + 1
    return "\n".join(lines)


def load_ids(path):
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as f:
        return set(json.load(f))


def save_ids(path, ids):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(sorted(ids), f, indent=0)
        f.write("\n")


def check_feed(feed, skip_ids):
    """Find one list's new and reopened listings without sending anything.

    Returns (new, reopened, pays, save, ids it tracks). Call save() once the summary holding
    this list's listings has been sent, so a failed send is retried on the next check. Listings
    whose ID is in skip_ids are already tracked by an earlier list, so they are left out here and
    never sent twice.
    """
    scoped = [
        l
        for l in fetch_listings(feed["listings_url"])
        if in_scope(l, feed["check_terms"]) and str(l["id"]) not in skip_ids
    ]
    current = [l for l in scoped if l.get("active") is True]
    current_ids = {str(l["id"]) for l in current}
    closed_now = {str(l["id"]) for l in scoped if l.get("active") is not True}
    seen = load_ids(feed["seen_path"])
    closed = load_ids(feed["closed_path"])
    label = feed["name"]

    if seen is None or closed is None:
        # First run for this list: record the current state without sending anything, so
        # existing listings do not flood the chat.
        save_ids(feed["seen_path"], (seen or set()) | current_ids)
        save_ids(feed["closed_path"], closed_now)
        print(f"{label}: seeded {len(current_ids)} open and {len(closed_now)} closed listings, "
              "no notifications sent")
        return [], [], {}, lambda: None, (seen or set()) | current_ids | closed_now

    reopened = [l for l in current if str(l["id"]) in closed]
    new = [l for l in current if str(l["id"]) not in seen and str(l["id"]) not in closed]

    # Pay is only on each listing's own page, so it is fetched just for listings about to be
    # sent. Listings below the pay bar are still recorded as seen so they are not fetched again.
    pays = {}
    for listing in new + reopened:
        pays[str(listing["id"])] = fetch_pay(listing)
        time.sleep(0.5)
    low_pay = [l for l in new + reopened if not pay_ok(pays[str(l["id"])])]
    for listing in low_pay:
        print(f"{label}: skipped for pay ({pay_text(pays[str(listing['id'])])}): "
              f"{listing.get('company_name')} | {listing.get('title')}")
    new = [l for l in new if pay_ok(pays[str(l["id"])])]
    reopened = [l for l in reopened if pay_ok(pays[str(l["id"])])]
    print(f"{label}: {len(current_ids)} open listings, {len(new)} new, {len(reopened)} reopened, "
          f"{len(low_pay)} below the pay bar")

    def save():
        save_ids(feed["seen_path"], seen | current_ids)
        save_ids(feed["closed_path"], closed_now)

    return new, reopened, pays, save, seen | current_ids | closed_now


def main():
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        sys.exit("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set")

    tracked = set()
    results = []
    for feed in FEEDS:
        try:
            new, reopened, pays, save, ids = check_feed(feed, tracked)
            results.append((feed, new, reopened, pays, save))
        except Exception as e:
            # One list failing to load should not stop the others from being checked.
            print(f"{feed['name']}: check failed: {e}", file=sys.stderr)
            ids = (load_ids(feed["seen_path"]) or set()) | (load_ids(feed["closed_path"]) or set())
        tracked |= ids

    pays = {}
    for _, _, _, feed_pays, _ in results:
        pays.update(feed_pays)
    # Full-Time first, then Internships, then every list's reopened listings together. A list
    # whose check failed still shows its section, with a count of 0.
    by_name = {f["name"]: (new, reo) for f, new, reo, _, _ in results}
    # Reopened lines say which list they came from, as "(Full-Time)" or "(Internship)".
    tags = {
        str(l["id"]): f["tag"] for f, _, reo, _, _ in results for l in reo
    }
    sections = [
        (f["label"], by_name.get(f["name"], ([], []))[0], f["readme_url"])
        for f in sorted(FEEDS, key=lambda f: f["label"] != "Full-Time")
    ]
    sections.append(("Reopened", [l for _, reo in by_name.values() for l in reo], None))
    text = summary(sections, pays, tags)
    if text is not None:
        try:
            send_message(token, chat_id, text)
        except Exception as e:
            # State is left as it was, so the same listings are sent on the next check.
            print(f"failed to send the summary: {e}", file=sys.stderr)
            return
        for feed, new, reopened, _, _ in results:
            for kind, listings in (("new", new), ("reopened", reopened)):
                for listing in listings:
                    print(f"{feed['name']}: notified ({kind}): {listing.get('company_name')} | "
                          f"{listing.get('title')}")
    for *_, save in results:
        save()


if __name__ == "__main__":
    main()
