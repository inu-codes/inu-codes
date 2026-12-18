"""Render two SVGs from validated, unauthenticated public GitHub data."""

import argparse
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from http.client import HTTPException
import json
from pathlib import Path
import re
import sys
import tempfile
from urllib.parse import parse_qs, urlsplit
from urllib.request import (
    HTTPRedirectHandler, ProxyHandler, Request, build_opener,
)
import xml.etree.ElementTree as ET


ACCOUNT = "inu-codes"
API = f"https://api.github.com/users/{ACCOUNT}"
EVENTS = f"{API}/events/public?per_page=100"
REPOS = f"{API}/repos?type=owner&per_page=100"
PAGE_SIZE = 100
EVENT_PAGES = 3
REPO_PAGES = 30
MAX_GITHUB_INT = 2**63 - 1
GENERATED_BRANCH = "profile-generated"
GENERATED_REPO = f"{ACCOUNT}/{ACCOUNT}"
EVENT_TYPES = {
    "PushEvent", "CreateEvent", "DeleteEvent", "IssuesEvent",
    "IssueCommentEvent", "PullRequestEvent", "PullRequestReviewEvent",
    "PullRequestReviewCommentEvent", "ReleaseEvent",
}
PALETTES = {
    "light": ("#f5f4ef", "#191919", "#50504c", "#c5c3bb"),
    "dark": ("#191919", "#f4f3ef", "#bebdb7", "#63625e"),
}
SVG_NS = "http://www.w3.org/2000/svg"
WEEK_ROWS = (143, 191, 239, 287)
DATE_X, COUNT_X = 32, 608
REPOS_X, STARS_X, TOTALS_Y = 32, 350, 357
MAX_RESPONSE_BYTES = 16 * 1024 * 1024


class InvalidData(ValueError):
    pass


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass(frozen=True)
class Snapshot:
    weeks: tuple
    counts: tuple
    capped: bool
    repositories: int
    stars: int


def unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise InvalidData("Duplicate GitHub JSON key")
        result[key] = value
    return result


def reject_constant(_value):
    raise InvalidData("Invalid GitHub JSON constant")


def fetch_page(url):
    opener = build_opener(ProxyHandler({}), NoRedirects())
    request = Request(url, headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": "inu-codes-profile-activity",
    })
    with opener.open(request, timeout=20) as response:
        if response.status != 200:
            raise InvalidData("GitHub did not return a complete response")
        body = response.read(MAX_RESPONSE_BYTES + 1)
        if len(body) > MAX_RESPONSE_BYTES:
            raise InvalidData("GitHub response exceeded the size limit")
        length = response.headers.get("Content-Length")
        if length is not None and (not length.isdecimal() or int(length) != len(body)):
            raise InvalidData("Incomplete GitHub response")
        rows = json.loads(
            body.decode("utf-8"), object_pairs_hook=unique_keys, parse_constant=reject_constant,
        )
        return rows, ", ".join(response.headers.get_all("Link", []))


def pages(endpoint, limit, fetch, *, allow_cap=False):
    last_page = None
    next_promised = False
    for page in range(1, limit + 1):
        rows, links = fetch(f"{endpoint}&page={page}")
        if type(rows) is not list or len(rows) > PAGE_SIZE:
            raise InvalidData("Invalid GitHub page")
        if next_promised and not rows:
            raise InvalidData("Advertised GitHub next page is empty")
        linked_pages = {}
        for link in links.split(",") if links else ():
            match = re.fullmatch(r'\s*<([^<>]+)>;\s*rel="(next|prev|first|last)"\s*', link)
            if match is None or match[2] in linked_pages:
                raise InvalidData("Invalid GitHub pagination header")
            page_values = parse_qs(urlsplit(match[1]).query).get("page", [])
            if len(page_values) != 1 or not re.fullmatch(r"[1-9][0-9]{0,8}", page_values[0]):
                raise InvalidData("Invalid GitHub pagination page number")
            linked_pages[match[2]] = int(page_values[0])
        # Follow the page number ourselves. GitHub may normalize the API URL
        # in Link headers, so use it only to check that pagination is coherent.
        next_page = linked_pages.get("next")
        advertised_last = linked_pages.get("last")
        if advertised_last is not None:
            if advertised_last < page or last_page not in (None, advertised_last):
                raise InvalidData("Contradictory GitHub last page")
            last_page = advertised_last
        if (
            linked_pages.get("first", 1) != 1
            or "prev" in linked_pages and linked_pages["prev"] != page - 1
            or next_page is not None and (
                len(rows) != PAGE_SIZE or next_page != page + 1
                or last_page is not None and next_page > last_page
            )
            or last_page is not None and page < last_page and next_page is None
        ):
            raise InvalidData("Incomplete GitHub page")
        yield rows
        if len(rows) < PAGE_SIZE or page == last_page:
            return
        next_promised = next_page is not None
    if not allow_cap:
        raise InvalidData("Could not verify the end of the repository listing")


def require_int(value, minimum):
    if type(value) is not int or not minimum <= value <= MAX_GITHUB_INT:
        raise InvalidData("Invalid GitHub integer")
    return value


def selected_events(rows, now):
    seen = {}
    for row in rows:
        if type(row) is not dict:
            raise InvalidData("Invalid public event")
        event_id = row.get("id")
        kind = row.get("type")
        created = row.get("created_at")
        actor = row.get("actor")
        repo = row.get("repo")
        if (
            row.get("public") is not True
            or type(event_id) is not str or not re.fullmatch(r"[1-9][0-9]{0,23}", event_id)
            or type(kind) is not str or not re.fullmatch(r"[A-Za-z]+Event", kind)
            or type(actor) is not dict or type(actor.get("login")) is not str
            or not actor["login"]
            or type(repo) is not dict or type(repo.get("name")) is not str
            or not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", repo["name"])
            or repo.get("private", False) is not False
            or repo.get("visibility", "public") != "public"
            or type(created) is not str
            or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", created)
        ):
            raise InvalidData("Invalid public event fields")
        repo_id = require_int(repo.get("id"), 1)
        instant = datetime.strptime(created, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        if instant > now:
            raise InvalidData("Public event has a future timestamp")

        generated = False
        if kind in {"PushEvent", "CreateEvent", "DeleteEvent"}:
            payload = row.get("payload")
            if type(payload) is not dict:
                raise InvalidData("Missing GitHub event payload")
            ref = payload.get("ref")
            if kind == "PushEvent":
                if type(ref) is not str or not ref.startswith("refs/"):
                    raise InvalidData("Invalid push ref")
                generated = ref == f"refs/heads/{GENERATED_BRANCH}"
            else:
                ref_type = payload.get("ref_type")
                if ref_type not in ("repository", "branch", "tag") or (
                    ref_type != "repository" and (type(ref) is not str or not ref)
                ):
                    raise InvalidData("Invalid GitHub branch or tag event")
                generated = ref_type == "branch" and ref == GENERATED_BRANCH

        generated = generated and repo["name"] == GENERATED_REPO
        signature = (kind, actor["login"], instant, repo_id, repo["name"], generated)
        if event_id in seen:
            if seen[event_id] != signature:
                raise InvalidData("Conflicting duplicate event")
            continue
        seen[event_id] = signature
        if actor["login"] == ACCOUNT and kind in EVENT_TYPES and not generated:
            yield instant


def repo_totals(fetch):
    ids = set()
    stars = 0
    for rows in pages(REPOS, REPO_PAGES, fetch):
        for row in rows:
            if (
                type(row) is not dict or row.get("private") is not False
                or row.get("visibility", "public") != "public"
                or type(row.get("owner")) is not dict or row["owner"].get("login") != ACCOUNT
            ):
                raise InvalidData("Invalid public repository")
            repo_id = require_int(row.get("id"), 1)
            if repo_id in ids:
                raise InvalidData("Duplicate public repository")
            ids.add(repo_id)
            stars += require_int(row.get("stargazers_count"), 0)
    return len(ids), stars


def week_monday(now):
    return now.date() - timedelta(days=now.weekday())


def collect(fetch=fetch_page, now=None):
    rows = [row for page in pages(EVENTS, EVENT_PAGES, fetch, allow_cap=True) for row in page]
    repositories, stars = repo_totals(fetch)
    now = now if now is not None else datetime.now(timezone.utc)
    monday = week_monday(now)
    first_week = monday - timedelta(weeks=3)
    counts = [0] * 4
    for instant in selected_events(rows, now):
        week = (instant.date() - first_week).days // 7
        if 0 <= week < len(counts):
            counts[week] += 1
    weeks = tuple(first_week + timedelta(weeks=week) for week in range(4))
    return Snapshot(weeks, tuple(counts), len(rows) == EVENT_PAGES * PAGE_SIZE, repositories, stars)


def render(snapshot, theme):
    paper, ink, secondary, line = PALETTES[theme]
    root = ET.Element("svg", {
        "xmlns": SVG_NS, "width": "640", "height": "484", "viewBox": "0 0 640 484",
        "role": "img", "aria-labelledby": "title description",
    })
    labels = [f"≥{count}" if snapshot.capped else str(count) for count in snapshot.counts]
    ET.SubElement(root, "title", id="title").text = "Public GitHub activity"
    ET.SubElement(root, "desc", id="description").text = (
        ", ".join(f"{week.isoformat()}: {label}" for week, label in zip(snapshot.weeks, labels))
        + f" (last week shown is partial). {snapshot.repositories} public repositories, "
        + f"{snapshot.stars} stars."
        + (" Counts are lower bounds because the feed reached 300 events." if snapshot.capped else "")
    )
    ET.SubElement(root, "rect", x="1", y="1", width="638", height="482", rx="18",
                  fill=paper, stroke=line, **{"stroke-width": "2"})
    sans = ET.SubElement(root, "g", **{"font-family": "system-ui, -apple-system, sans-serif"})
    mono = ET.SubElement(root, "g", **{"font-family": "ui-monospace, SFMono-Regular, Consolas, monospace"})

    def label(group, x, y, value, size, fill, anchor="start"):
        ET.SubElement(group, "text", x=str(x), y=str(y), fill=fill, **{
            "font-size": str(size), "text-anchor": anchor,
        }).text = value

    label(sans, 32, 54, "Public GitHub activity", 40, ink)
    label(mono, 32, 92, "EVENTS BY WEEK · UTC", 26, secondary)
    scale = max(1, *snapshot.counts)
    for index, (y, week, count, count_label) in enumerate(zip(WEEK_ROWS, snapshot.weeks, snapshot.counts, labels)):
        label(mono, DATE_X, y, week.isoformat(), 28, ink)
        ET.SubElement(root, "rect", x="221", y=str(y - 16), width="300", height="12", rx="6", fill=line)
        if count:
            ET.SubElement(root, "rect", x="221", y=str(y - 16), width=str(max(4, count * 300 // scale)),
                          height="12", rx="6", fill=secondary if index == 3 else ink)
        label(mono, COUNT_X, y, count_label, 28, ink, "end")

    ET.SubElement(root, "line", x1="32", x2="608", y1="314", y2="314", stroke=line)
    label(sans, REPOS_X, TOTALS_Y, f"{snapshot.repositories:,}", 38, ink)
    label(sans, STARS_X, TOTALS_Y, f"{snapshot.stars:,}", 38, ink)
    label(sans, 32, 389, "Public repositories", 26, secondary)
    label(sans, 350, 389, "Stars received", 26, secondary)
    label(sans, 32, 430, "Source: GitHub REST API · Current week partial", 24, secondary)
    note = "Lower bounds · 300-event cap reached" if snapshot.capped else "Public feed · Up to 6 hours delayed"
    label(sans, 32, 462, note, 24, secondary)
    return ET.tostring(root, encoding="utf-8") + b"\n"


def validate_svg(data):
    if b"<!" in data or b"<?" in data:
        raise InvalidData("Unexpected generated SVG markup")
    root = ET.fromstring(data)
    attributes = {
        "svg": "width height viewBox role aria-labelledby",
        "title": "id",
        "desc": "id",
        "rect": "x y width height rx fill stroke stroke-width",
        "line": "x1 x2 y1 y2 stroke",
        "g": "font-family",
        "text": "x y fill font-size text-anchor",
    }
    if root.tag != f"{{{SVG_NS}}}svg":
        raise InvalidData("Generated image is not an SVG")
    for node in root.iter():
        namespace, _, name = node.tag.partition("}")
        if (
            namespace != "{" + SVG_NS or name not in attributes
            or set(node.attrib) - set(attributes[name].split())
            or any("url(" in value.lower() for value in node.attrib.values())
        ):
            raise InvalidData("Unexpected generated SVG element or attribute")
    return root


def svg_snapshot(root):
    def field(x, y):
        return root.findtext(f".//{{{SVG_NS}}}text[@x='{x}'][@y='{y}']", default="")

    labels = tuple(field(COUNT_X, y) for y in WEEK_ROWS)
    capped = labels[0].startswith("≥")
    try:
        weeks = tuple(date.fromisoformat(field(DATE_X, y)) for y in WEEK_ROWS)
        counts = tuple(int(label.removeprefix("≥")) for label in labels)
        repositories = int(field(REPOS_X, TOTALS_Y).replace(",", ""))
        stars = int(field(STARS_X, TOTALS_Y).replace(",", ""))
    except ValueError:
        raise InvalidData("Missing or invalid generated SVG date or number") from None
    event_count = sum(counts)
    event_limit = EVENT_PAGES * PAGE_SIZE
    if (
        weeks[0].weekday() != 0
        or any(week - weeks[0] != timedelta(weeks=index) for index, week in enumerate(weeks))
        or any(label.startswith("≥") != capped for label in labels)
        or any(count < 0 for count in counts)
        or event_count > event_limit or event_count == event_limit and not capped
        or not 0 <= repositories <= REPO_PAGES * PAGE_SIZE
        or not 0 <= stars <= repositories * MAX_GITHUB_INT
    ):
        raise InvalidData("Invalid generated SVG activity snapshot")
    return Snapshot(weeks, counts, capped, repositories, stars)


def validate_svg_pair(images):
    light, dark = (svg_snapshot(validate_svg(images[theme])) for theme in PALETTES)
    if light != dark:
        raise InvalidData("Generated SVGs contain different activity snapshots")
    for theme in PALETTES:
        if images[theme] != render(light, theme):
            raise InvalidData("Generated SVG does not match the expected theme render")
    return light


def validate_publication_week(snapshot, now):
    if snapshot.weeks[-1] != week_monday(now.astimezone(timezone.utc)):
        raise InvalidData("Generated SVG pair must show the current UTC week")


def generate(destination, fetch=fetch_page, now=None):
    if destination.exists() or destination.is_symlink():
        raise InvalidData("Staging directory already exists")
    snapshot = collect(fetch, now)
    images = {theme: render(snapshot, theme) for theme in PALETTES}
    validate_svg_pair(images)

    with tempfile.TemporaryDirectory(dir=destination.parent) as temporary:
        output = Path(temporary) / "activity"
        output.mkdir()
        for theme, data in images.items():
            (output / f"activity-{theme}.svg").write_bytes(data)
        output.rename(destination)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    try:
        generate(args.destination)
    except (OSError, HTTPException, ValueError, ET.ParseError):
        # Response content and account data must not reach workflow logs.
        sys.exit("Profile refresh failed. Previous SVGs were left in place.")


if __name__ == "__main__":
    main()
