"""
Cambridge University International Summer Programme – Week 2 Course Finder
==========================================================================
Finds all courses available during Week 2 (19–25 July 2026) of the
Cambridge PACE / ICE International Summer Programme.

The site (pace.cam.ac.uk) runs on Drupal and exposes a JSON:API endpoint
as well as a regular HTML course-listing page. This script tries both
approaches and falls back gracefully.

Usage:
    python3 cambridge_week2_courses.py
    python3 cambridge_week2_courses.py --format json
    python3 cambridge_week2_courses.py --output courses.json
    python3 cambridge_week2_courses.py --week 3          # fetch a different week
    python3 cambridge_week2_courses.py --debug           # verbose output

Requirements:
    pip install requests beautifulsoup4 lxml
"""

import argparse
import json
import re
import sys
import time
from dataclasses import asdict, dataclass, field
from typing import Optional
from urllib.parse import urljoin, urlencode

try:
    import requests
    from bs4 import BeautifulSoup
except ImportError:
    print("Missing dependencies. Please run:")
    print("  pip install requests beautifulsoup4 lxml")
    sys.exit(1)


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

BASE_URL = "https://www.pace.cam.ac.uk"

COURSES_PAGE = (
    f"{BASE_URL}/course-type/international-summer-programme"
    "/international-summer-programme-courses"
)

# Drupal JSON:API – the content type name may vary; we try several candidates
JSONAPI_PATHS = [
    "/jsonapi/node/course",
    "/jsonapi/node/isp_course",
    "/jsonapi/node/summer_course",
    "/jsonapi/node/programme_course",
]

WEEK_DATES = {
    1: "12–18 July 2026",
    2: "19–25 July 2026",
    3: "26 July – 1 August 2026",
    4: "2–8 August 2026",
}

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-GB,en-US;q=0.9,en;q=0.8",
    "Referer": BASE_URL,
}

JSONAPI_HEADERS = {
    **HEADERS,
    "Accept": "application/vnd.api+json",
}


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

@dataclass
class Course:
    title: str
    url: str
    weeks: list[str] = field(default_factory=list)
    time_of_day: str = ""          # AM / PM / AM+PM
    sessions: str = ""             # e.g. "10 sessions"
    subject_stream: str = ""       # Business & Innovation, Science, …
    description: str = ""
    tutor: str = ""
    course_code: str = ""

    def __str__(self) -> str:
        lines = [f"  {self.title}"]
        if self.course_code:
            lines.append(f"    Code       : {self.course_code}")
        if self.subject_stream:
            lines.append(f"    Stream     : {self.subject_stream}")
        if self.time_of_day:
            lines.append(f"    Time       : {self.time_of_day}")
        if self.sessions:
            lines.append(f"    Sessions   : {self.sessions}")
        if self.weeks:
            lines.append(f"    Weeks      : {', '.join(self.weeks)}")
        if self.tutor:
            lines.append(f"    Tutor      : {self.tutor}")
        if self.description:
            short = self.description[:200].rstrip()
            if len(self.description) > 200:
                short += "…"
            lines.append(f"    Description: {short}")
        lines.append(f"    URL        : {self.url}")
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# HTTP session
# ---------------------------------------------------------------------------

def make_session() -> requests.Session:
    session = requests.Session()
    session.headers.update(HEADERS)
    # Brief delay between requests to be polite
    return session


def get_with_retry(
    session: requests.Session,
    url: str,
    *,
    params: Optional[dict] = None,
    headers: Optional[dict] = None,
    max_retries: int = 3,
    debug: bool = False,
) -> Optional[requests.Response]:
    """GET with exponential back-off on transient errors."""
    for attempt in range(max_retries):
        try:
            if debug:
                full_url = url
                if params:
                    full_url += "?" + urlencode(params)
                print(f"[debug] GET {full_url}", file=sys.stderr)
            resp = session.get(
                url,
                params=params,
                headers=headers,
                timeout=20,
                allow_redirects=True,
            )
            if debug:
                print(f"[debug] → {resp.status_code}", file=sys.stderr)
            if resp.status_code == 200:
                return resp
            if resp.status_code in (429, 503):
                wait = 2 ** attempt
                print(f"Rate limited / unavailable; waiting {wait}s …", file=sys.stderr)
                time.sleep(wait)
                continue
            return resp  # let caller handle 4xx
        except requests.exceptions.ProxyError as exc:
            # Proxy failures won't be fixed by retrying
            if debug:
                print(f"[debug] proxy error (no retry): {exc}", file=sys.stderr)
            return None
        except requests.RequestException as exc:
            if debug:
                print(f"[debug] request error: {exc}", file=sys.stderr)
            if attempt < max_retries - 1:
                time.sleep(2 ** attempt)
    return None


# ---------------------------------------------------------------------------
# Strategy 1 – Drupal JSON:API
# ---------------------------------------------------------------------------

def _week_filter_params(week: int) -> dict:
    """Build Drupal JSON:API filter params for a given week number."""
    # Common field names used by ICE/PACE Drupal sites
    # We include several variants to maximise chances of success
    return {
        f"filter[field_isp_week][value]": str(week),
        "page[limit]": "200",
        "fields[node--course]": (
            "title,field_course_code,field_isp_week,field_time_of_day,"
            "field_sessions,field_subject_stream,body,field_tutor,path"
        ),
    }


def try_jsonapi(session: requests.Session, week: int, debug: bool = False) -> list[Course]:
    """Attempt to retrieve courses via Drupal JSON:API."""
    courses: list[Course] = []

    for path in JSONAPI_PATHS:
        url = BASE_URL + path
        params = _week_filter_params(week)
        resp = get_with_retry(
            session, url, params=params,
            headers=JSONAPI_HEADERS, debug=debug
        )
        if resp is None or resp.status_code != 200:
            continue

        try:
            data = resp.json()
        except json.JSONDecodeError:
            continue

        items = data.get("data", [])
        if not items:
            # Try without the week filter – maybe we need different field names
            resp2 = get_with_retry(
                session, url,
                params={"page[limit]": "200"},
                headers=JSONAPI_HEADERS, debug=debug,
            )
            if resp2 and resp2.status_code == 200:
                try:
                    data2 = resp2.json()
                    items = data2.get("data", [])
                    if debug:
                        print(
                            f"[debug] unfiltered JSON:API returned {len(items)} items",
                            file=sys.stderr,
                        )
                    # Filter in Python
                    items = _filter_jsonapi_items_by_week(items, week, debug)
                except json.JSONDecodeError:
                    pass

        for item in items:
            attrs = item.get("attributes", {})
            title = attrs.get("title", "Unknown")
            path_obj = attrs.get("path", {})
            alias = path_obj.get("alias", "") if isinstance(path_obj, dict) else ""
            course_url = urljoin(BASE_URL, alias) if alias else BASE_URL

            body = attrs.get("body", {}) or {}
            description = body.get("value", "") if isinstance(body, dict) else ""
            description = re.sub(r"<[^>]+>", " ", description).strip()

            weeks_raw = attrs.get("field_isp_week", [])
            if isinstance(weeks_raw, int):
                weeks_raw = [weeks_raw]
            week_labels = [f"Week {w}" for w in (weeks_raw or [])]

            courses.append(
                Course(
                    title=title,
                    url=course_url,
                    course_code=attrs.get("field_course_code", ""),
                    subject_stream=attrs.get("field_subject_stream", ""),
                    time_of_day=attrs.get("field_time_of_day", ""),
                    sessions=str(attrs.get("field_sessions", "")),
                    tutor=attrs.get("field_tutor", ""),
                    weeks=week_labels,
                    description=description,
                )
            )

        if courses:
            print(
                f"[JSON:API] Found {len(courses)} courses via {path}",
                file=sys.stderr,
            )
            break

    return courses


def _filter_jsonapi_items_by_week(items: list, week: int, debug: bool) -> list:
    """Filter JSON:API items to those that include the given week."""
    out = []
    for item in items:
        attrs = item.get("attributes", {})
        for key, val in attrs.items():
            if "week" in key.lower():
                if debug:
                    print(f"[debug] week field '{key}' = {val!r}", file=sys.stderr)
                if isinstance(val, list) and week in val:
                    out.append(item)
                    break
                if isinstance(val, int) and val == week:
                    out.append(item)
                    break
                if isinstance(val, str) and str(week) in val:
                    out.append(item)
                    break
    return out


# ---------------------------------------------------------------------------
# Strategy 2 – HTML scraping
# ---------------------------------------------------------------------------

def scrape_html(session: requests.Session, week: int, debug: bool = False) -> list[Course]:
    """Scrape the HTML course listing page, filtering for the given week."""
    # The page may support query parameters for filtering
    filter_params_candidates = [
        {"week": str(week)},
        {"field_isp_week": str(week)},
        {"weeks": str(week)},
        {},  # no filter – scrape everything and filter in Python
    ]

    courses: list[Course] = []

    for params in filter_params_candidates:
        resp = get_with_retry(session, COURSES_PAGE, params=params or None, debug=debug)
        if resp is None or resp.status_code != 200:
            continue

        soup = BeautifulSoup(resp.text, "lxml")
        found = _parse_course_cards(soup, week, debug)

        if found:
            courses = found
            break
        elif not params:
            # Last resort with no params still yielded nothing
            break

    return courses


def _parse_course_cards(soup: BeautifulSoup, week: int, debug: bool) -> list[Course]:
    """Extract course data from parsed HTML."""
    courses: list[Course] = []

    # --- Try common Drupal view / card selectors ---
    selectors = [
        "article.course",
        "div.course-card",
        "div.views-row",
        "li.course",
        "div.view-content > div",
        "table.views-table tbody tr",
    ]

    container = None
    for sel in selectors:
        items = soup.select(sel)
        if items:
            container = items
            if debug:
                print(f"[debug] HTML selector '{sel}' → {len(items)} items", file=sys.stderr)
            break

    if not container:
        # Fallback: find all links that look like course links
        container = _fallback_link_list(soup, debug)

    week_str = f"week {week}"
    week_label = f"Week {week}"

    for item in container:
        title_el = (
            item.select_one("h2, h3, h4, .course-title, .views-field-title a, td.views-field-title")
            or item.find(["h2", "h3", "h4"])
        )
        if not title_el:
            continue

        title = title_el.get_text(strip=True)
        if not title:
            continue

        link_el = item.select_one("a[href]") or title_el.find_parent("a")
        if not link_el and title_el.name == "a":
            link_el = title_el

        href = link_el["href"] if link_el else ""
        course_url = urljoin(BASE_URL, href) if href else COURSES_PAGE

        # Check if this card mentions the target week
        card_text = item.get_text(" ", strip=True).lower()
        if week_str not in card_text and week_label.lower() not in card_text:
            # If no week filtering metadata found at all, include by default
            # (we may be on a pre-filtered page)
            if any(f"week {w}" in card_text for w in range(1, 5)):
                continue  # card mentions OTHER weeks – skip

        # Extract metadata
        weeks_found = re.findall(r"[Ww]eek\s*(\d)", card_text)
        week_labels = list({f"Week {w}" for w in weeks_found}) or [week_label]

        time_of_day = ""
        for pattern in [r"\b(AM|PM|am|pm)\b", r"\b(morning|afternoon)\b"]:
            m = re.search(pattern, card_text, re.IGNORECASE)
            if m:
                time_of_day = m.group(1).upper()
                break

        sessions_m = re.search(r"(\d+)\s*session", card_text, re.IGNORECASE)
        sessions = f"{sessions_m.group(1)} sessions" if sessions_m else ""

        # Subject stream
        stream = ""
        for s in [
            "Business & Innovation",
            "Global Challenges",
            "History, Literature & Philosophy",
            "Science",
        ]:
            if s.lower() in card_text:
                stream = s
                break

        desc_el = item.select_one("p, .description, .views-field-body")
        description = desc_el.get_text(strip=True) if desc_el else ""

        courses.append(
            Course(
                title=title,
                url=course_url,
                weeks=week_labels,
                time_of_day=time_of_day,
                sessions=sessions,
                subject_stream=stream,
                description=description,
            )
        )

    return courses


def _fallback_link_list(soup: BeautifulSoup, debug: bool) -> list:
    """Return anchor tags that look like individual course links."""
    links = soup.find_all(
        "a",
        href=re.compile(r"/courses?/|/node/\d+|/isp/|summer.programme"),
    )
    if debug:
        print(f"[debug] fallback link list → {len(links)} links", file=sys.stderr)
    return links


# ---------------------------------------------------------------------------
# Strategy 3 – Course search endpoint
# ---------------------------------------------------------------------------

def try_course_search(session: requests.Session, week: int, debug: bool = False) -> list[Course]:
    """Try the /course-search endpoint with week filter."""
    search_url = f"{BASE_URL}/course-search"
    param_variants = [
        {"type": "international-summer-programme", "week": str(week)},
        {"course_type": "international-summer-programme", "isp_week": str(week)},
        {"field_course_type": "isp", "week": str(week)},
    ]

    for params in param_variants:
        resp = get_with_retry(session, search_url, params=params, debug=debug)
        if resp and resp.status_code == 200:
            soup = BeautifulSoup(resp.text, "lxml")
            found = _parse_course_cards(soup, week, debug)
            if found:
                print(
                    f"[course-search] Found {len(found)} courses",
                    file=sys.stderr,
                )
                return found

    return []


# ---------------------------------------------------------------------------
# Scrape individual course detail pages
# ---------------------------------------------------------------------------

def enrich_course(session: requests.Session, course: Course, debug: bool = False) -> None:
    """Fetch the course detail page to fill in missing fields."""
    if not course.url or course.url == BASE_URL:
        return
    resp = get_with_retry(session, course.url, debug=debug)
    if not resp or resp.status_code != 200:
        return

    soup = BeautifulSoup(resp.text, "lxml")

    # Description
    if not course.description:
        for sel in ["div.field--name-body", "div.course-description", "article p"]:
            el = soup.select_one(sel)
            if el:
                course.description = el.get_text(strip=True)
                break

    # Tutor
    if not course.tutor:
        for sel in [
            "div.field--name-field-tutor",
            "span.tutor",
            "p.tutor",
            ".views-field-field-tutor",
        ]:
            el = soup.select_one(sel)
            if el:
                course.tutor = el.get_text(strip=True)
                break

    # Week info from detail page
    if not course.weeks:
        text = soup.get_text(" ")
        weeks_found = re.findall(r"[Ww]eek\s*(\d)", text)
        course.weeks = list({f"Week {w}" for w in weeks_found})


# ---------------------------------------------------------------------------
# Output helpers
# ---------------------------------------------------------------------------

def print_courses(courses: list[Course], week: int) -> None:
    date_str = WEEK_DATES.get(week, f"Week {week}")
    print(f"\n{'='*70}")
    print(f" Cambridge International Summer Programme – Week {week} ({date_str})")
    print(f" Total courses found: {len(courses)}")
    print(f"{'='*70}\n")

    if not courses:
        print("  No courses found. The website may require JavaScript or a login.")
        print(f"  Please visit: {COURSES_PAGE}")
        return

    # Group by subject stream
    streams: dict[str, list[Course]] = {}
    for c in sorted(courses, key=lambda x: (x.subject_stream, x.title)):
        streams.setdefault(c.subject_stream or "Other", []).append(c)

    for stream_name, stream_courses in sorted(streams.items()):
        print(f"── {stream_name} ({len(stream_courses)} courses) ──")
        for c in stream_courses:
            print(c)
            print()


def save_json(courses: list[Course], path: str) -> None:
    data = [asdict(c) for c in courses]
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    print(f"Saved {len(data)} courses → {path}", file=sys.stderr)


def save_csv(courses: list[Course], path: str) -> None:
    import csv

    fields = ["title", "subject_stream", "time_of_day", "sessions", "weeks", "tutor", "url", "description"]
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for c in courses:
            row = asdict(c)
            row["weeks"] = ", ".join(row.get("weeks", []))
            writer.writerow(row)
    print(f"Saved {len(courses)} courses → {path}", file=sys.stderr)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Find Week 2 courses at the Cambridge University "
                    "International Summer Programme (PACE/ICE)."
    )
    p.add_argument(
        "--week", type=int, default=2,
        help="Which week to fetch (1–4, default: 2 = 19–25 July 2026)",
    )
    p.add_argument(
        "--format", choices=["text", "json", "csv"], default="text",
        help="Output format (default: text)",
    )
    p.add_argument(
        "--output", "-o",
        help="Write results to this file instead of stdout",
    )
    p.add_argument(
        "--enrich", action="store_true",
        help="Visit each course detail page to fill in missing info (slow)",
    )
    p.add_argument(
        "--debug", action="store_true",
        help="Print debug information to stderr",
    )
    return p.parse_args()


def main() -> None:
    args = parse_args()
    week = args.week

    if week not in range(1, 5):
        print(f"Error: --week must be 1–4 (got {week})", file=sys.stderr)
        sys.exit(1)

    date_str = WEEK_DATES.get(week, f"Week {week}")
    print(
        f"Searching for Week {week} ({date_str}) courses at Cambridge PACE …",
        file=sys.stderr,
    )

    session = make_session()
    courses: list[Course] = []

    # --- Try strategies in order ---
    print("[1/3] Trying Drupal JSON:API …", file=sys.stderr)
    courses = try_jsonapi(session, week, debug=args.debug)

    if not courses:
        print("[2/3] Trying course listing HTML page …", file=sys.stderr)
        courses = scrape_html(session, week, debug=args.debug)

    if not courses:
        print("[3/3] Trying course-search endpoint …", file=sys.stderr)
        courses = try_course_search(session, week, debug=args.debug)

    # --- Optional: enrich from detail pages ---
    if args.enrich and courses:
        print(
            f"Enriching {len(courses)} courses from detail pages …",
            file=sys.stderr,
        )
        for i, course in enumerate(courses, 1):
            if args.debug:
                print(f"  [{i}/{len(courses)}] {course.title}", file=sys.stderr)
            enrich_course(session, course, debug=args.debug)
            time.sleep(0.5)  # polite delay

    # --- Output ---
    if args.format == "json":
        data = json.dumps([asdict(c) for c in courses], indent=2, ensure_ascii=False)
        if args.output:
            with open(args.output, "w", encoding="utf-8") as f:
                f.write(data)
            print(f"Saved JSON → {args.output}", file=sys.stderr)
        else:
            print(data)
    elif args.format == "csv":
        if args.output:
            save_csv(courses, args.output)
        else:
            import csv, io
            fields = ["title", "subject_stream", "time_of_day", "sessions", "weeks", "tutor", "url"]
            buf = io.StringIO()
            writer = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore")
            writer.writeheader()
            for c in courses:
                row = asdict(c)
                row["weeks"] = ", ".join(row.get("weeks", []))
                writer.writerow(row)
            print(buf.getvalue())
    else:
        if args.output:
            import io, contextlib
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                print_courses(courses, week)
            with open(args.output, "w", encoding="utf-8") as f:
                f.write(buf.getvalue())
            print(f"Saved text → {args.output}", file=sys.stderr)
        else:
            print_courses(courses, week)

    if not courses:
        print(
            "\nThe site may require JavaScript (a browser) to render course listings.\n"
            "Try visiting the page directly in your browser:\n"
            f"  {COURSES_PAGE}\n"
            "and filter by Week 2.",
            file=sys.stderr,
        )
        sys.exit(1)


if __name__ == "__main__":
    main()
