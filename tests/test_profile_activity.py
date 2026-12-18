from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from email.message import Message
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import URLError
import xml.etree.ElementTree as ET

from scripts import profile_activity as activity


ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 1, 28, 12, tzinfo=timezone.utc)
NS = {"svg": activity.SVG_NS}


def event(number, created="2026-01-26T00:00:00Z", kind="PushEvent", **fields):
    return {
        "id": str(number),
        "public": True,
        "actor": {"login": activity.ACCOUNT},
        "repo": {"id": 1, "name": "inu-codes/inu-codes"},
        "type": kind,
        "created_at": created,
        "payload": {"ref": "refs/heads/main"},
        **fields,
    }


def repo(number, stars=0, **fields):
    return {
        "id": number, "private": False, "visibility": "public",
        "owner": {"login": activity.ACCOUNT}, "stargazers_count": stars, **fields,
    }


class Fixture:
    """Synthetic pages. No network transport is used."""

    def __init__(self, events=(), repos=()):
        self.pages = {}
        self.calls = []
        for endpoint, rows in ((activity.EVENTS, events), (activity.REPOS, repos)):
            rows = list(rows)
            for offset in range(0, len(rows) + 1, 100):
                page = offset // 100 + 1
                link = f'<{endpoint}&page={page + 1}>; rel="next"' if len(rows) > offset + 100 else ""
                self.pages[f"{endpoint}&page={page}"] = (rows[offset:offset + 100], link)

    def __call__(self, url):
        self.calls.append(url)
        return self.pages[url]


class ActivityTests(unittest.TestCase):
    @patch.object(activity, "build_opener")
    def test_transport_only_sends_unauthenticated_get_and_rejects_partial_json(self, opener):
        response = opener.return_value.open.return_value.__enter__.return_value
        response.status = 200
        response.headers = Message()
        response.read.return_value = b"[]"
        url = f"{activity.EVENTS}&page=1"
        self.assertEqual(activity.fetch_page(url), ([], ""))
        request = opener.return_value.open.call_args.args[0]
        self.assertEqual((request.full_url, request.get_method()), (url, "GET"))
        self.assertIsNone(request.get_header("Authorization"))
        self.assertIsNone(request.get_header("Cookie"))
        self.assertIsNone(opener.call_args.args[1].redirect_request(None, None, 302, None, None, url))
        for body in (b'[{"public": false, "public": true}]', b"[NaN]", b"["):
            with self.subTest(body=body), self.assertRaises(ValueError):
                response.read.return_value = body
                activity.fetch_page(url)
        response.read.return_value = b"[]"
        response.headers["Content-Length"] = "3"
        with self.assertRaises(activity.InvalidData):
            activity.fetch_page(url)

    def test_week_boundaries_selected_events_and_totals(self):
        first = event(1, "2026-01-05T00:00:00Z", "IssuesEvent")
        snapshot = activity.collect(Fixture([
            event(2, "2026-01-04T23:59:59Z"),
            first, first.copy(),
            event(3, "2026-01-18T23:59:59Z"),
            event(4, "2026-01-19T00:00:00Z", "PullRequestReviewEvent"),
            event(5, "2026-01-25T23:59:59Z", "ReleaseEvent"),
            event(6),
            event(7, kind="WatchEvent"),
            event(8, actor={"login": "INU-CODES"}),
            event(9, actor={"login": "github-actions[bot]"}),
            event(10, payload={"ref": "refs/heads/profile-generated"}),
            event(11, kind="CreateEvent", payload={"ref": "profile-generated", "ref_type": "branch"}),
            event(12, kind="DeleteEvent", payload={"ref": "profile-generated", "ref_type": "branch"}),
            event(13, kind="CreateEvent", payload={"ref": "profile-generated", "ref_type": "tag"}),
        ], [repo(1, 4), repo(2, 7, fork=True, archived=True)]), NOW)
        self.assertEqual(snapshot.counts, (1, 1, 2, 2))
        self.assertEqual([str(week) for week in snapshot.weeks],
                         ["2026-01-05", "2026-01-12", "2026-01-19", "2026-01-26"])
        self.assertEqual((snapshot.repositories, snapshot.stars), (2, 11))
        self.assertFalse(snapshot.capped)

    def test_event_cap_and_cross_page_duplicate(self):
        fixture = Fixture([event(n) for n in range(1, 300)] + [event(100), event(300)])
        for page in (1, 2, 3):
            url = f"{activity.EVENTS}&page={page}"
            rows, _ = fixture.pages[url]
            fixture.pages[url] = rows, (
                f'<{activity.EVENTS}&page={page + 1}>; rel="next", '
                f'<{activity.EVENTS}&page=4>; rel="last"'
            )
        snapshot = activity.collect(fixture, NOW)
        self.assertTrue(snapshot.capped)
        self.assertEqual(snapshot.counts, (0, 0, 0, 299))
        self.assertEqual(fixture.calls[:3], [f"{activity.EVENTS}&page={page}" for page in (1, 2, 3)])
        self.assertNotIn(f"{activity.EVENTS}&page=4", fixture.calls)
        chart = activity.render(snapshot, "dark").decode()
        self.assertIn("≥299", chart)
        self.assertIn("≥0", chart)
        self.assertIn("300-event cap reached", chart)

        terminal = Fixture([event(n) for n in range(1, 301)])
        first, third = (f"{activity.EVENTS}&page={n}" for n in (1, 3))
        rows, link = terminal.pages[first]
        terminal.pages[first] = rows, f'{link}, <{third}>; rel="last"'
        self.assertTrue(activity.collect(terminal, NOW).capped)
        self.assertNotIn(f"{activity.EVENTS}&page=4", terminal.calls)
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "stage"
            activity.generate(output, fixture, NOW)
            for theme in activity.PALETTES:
                self.assertEqual((output / f"activity-{theme}.svg").read_bytes(),
                                 activity.render(snapshot, theme))

    def test_repo_pagination_complete_or_fail(self):
        rows = [repo(n, 1) for n in range(1, 102)]
        fixture = Fixture(repos=rows)
        snapshot = activity.collect(fixture, NOW)
        self.assertEqual((snapshot.repositories, snapshot.stars), (101, 101))
        self.assertEqual(fixture.calls[-2:], [f"{activity.REPOS}&page={page}" for page in (1, 2)])
        # Exactly one full page still requires a terminal response.
        fixture = Fixture(repos=rows[:100])
        self.assertEqual(activity.collect(fixture, NOW).repositories, 100)
        self.assertEqual(fixture.calls[-1], f"{activity.REPOS}&page=2")
        for rejected in (rows[:100] + [rows[0]], [repo(n) for n in range(1, 3001)]):
            with self.subTest(length=len(rejected)), self.assertRaises(activity.InvalidData):
                activity.collect(Fixture(repos=rejected), NOW)

    def test_rejects_partial_or_malformed_pages(self):
        for rows, header in [
            ({"message": "unavailable"}, ""),
            ([], f'<{activity.REPOS}&page=2>; rel="next"'),
            ([], f'<{activity.REPOS}&page=3>; rel="last"'),
            ([repo(n) for n in range(1, 101)], f'<{activity.REPOS}&page=3>; rel="next"'),
            ([], f'<{activity.REPOS}&page=0>; rel="last"'),
            ([], f'<{activity.REPOS}&page=1&page=2>; rel="last"'),
            ([], f'<{activity.REPOS}&page=2>; rel="first"'),
            ([], f'<{activity.REPOS}&page=1>; rel="prev"'),
            ([], "malformed"),
        ]:
            with self.subTest(header=header), self.assertRaises(activity.InvalidData):
                fixture = Fixture()
                fixture.pages[f"{activity.REPOS}&page=1"] = rows, header
                activity.collect(fixture, NOW)

    def test_advertised_last_page_is_required_before_staging(self):
        fixture = Fixture(repos=[repo(n, 1) for n in range(1, 202)])
        first, second, third = (f"{activity.REPOS}&page={n}" for n in (1, 2, 3))
        first_rows, first_link = fixture.pages[first]
        fixture.pages[first] = first_rows, f'{first_link}, <{third}>; rel="last"'
        second_rows, second_link = fixture.pages[second]
        fixture.pages[third] = fixture.pages[third][0], f'<{second}>; rel="prev"'
        snapshot = activity.collect(fixture, NOW)
        self.assertEqual((snapshot.repositories, snapshot.stars), (201, 201))
        self.assertEqual(fixture.calls[-3:], [first, second, third])

        for rows, header in (
            ([], ""),
            (second_rows[:1], ""),
            (second_rows, ""),
            (second_rows[:1], second_link),
            (second_rows, f'<{second}>; rel="last"'),
            (second_rows, f'{second_link}, <{activity.REPOS}&page=4>; rel="last"'),
            (second_rows, f'{second_link}, <{first}>; rel="last"'),
            (second_rows, f'{second_link}, <{second}>; rel="last"'),
        ):
            with self.subTest(rows=len(rows), header=header), tempfile.TemporaryDirectory() as tmp:
                output = Path(tmp) / "stage"
                fixture.pages[second] = rows, header
                with self.assertRaises(activity.InvalidData):
                    activity.generate(output, fixture, NOW)
                self.assertFalse(output.exists())

    def test_next_cannot_extend_past_advertised_last_page(self):
        fixture = Fixture(repos=[repo(n) for n in range(1, 202)])
        first, second = (f"{activity.REPOS}&page={n}" for n in (1, 2))
        rows, link = fixture.pages[first]
        fixture.pages[first] = rows, f'{link}, <{second}>; rel="last"'
        with self.assertRaises(activity.InvalidData):
            activity.collect(fixture, NOW)

    def test_empty_advertised_next_page_preserves_staged_pair(self):
        for endpoint, rows in (
            (activity.EVENTS, {"events": [event(n) for n in range(1, 101)]}),
            (activity.REPOS, {"repos": [repo(n, 1) for n in range(1, 101)]}),
        ):
            for advertise_last in (False, True):
                with self.subTest(endpoint=endpoint, advertise_last=advertise_last), \
                     tempfile.TemporaryDirectory() as tmp:
                    parent = Path(tmp)
                    previous, failed = parent / "previous", parent / "failed"
                    activity.generate(previous, Fixture(), NOW)
                    previous_bytes = {p.name: p.read_bytes() for p in previous.iterdir()}
                    fixture = Fixture(**rows)
                    first, next_url = (f"{endpoint}&page={n}" for n in (1, 2))
                    link = f'<{next_url}>; rel="next"'
                    if advertise_last:
                        link += f', <{next_url}>; rel="last"'
                    fixture.pages[first] = fixture.pages[first][0], link
                    with self.assertRaisesRegex(activity.InvalidData, "Advertised GitHub next page is empty"):
                        activity.generate(failed, fixture, NOW)
                    self.assertIn(next_url, fixture.calls)
                    self.assertFalse(failed.exists())
                    self.assertEqual(previous_bytes, {p.name: p.read_bytes() for p in previous.iterdir()})

    def test_voluntary_empty_page_after_full_page_can_stage(self):
        fixture = Fixture(events=[event(n) for n in range(1, 101)],
                          repos=[repo(n, 1) for n in range(1, 101)])
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "stage"
            activity.generate(output, fixture, NOW)
            weeks = tuple(date(2026, 1, 5) + timedelta(weeks=index) for index in range(4))
            expected = activity.Snapshot(weeks, (0, 0, 0, 100), False, 100, 100)
            for theme in activity.PALETTES:
                self.assertEqual((output / f"activity-{theme}.svg").read_bytes(),
                                 activity.render(expected, theme))
            self.assertEqual(fixture.calls, [
                f"{endpoint}&page={page}"
                for endpoint in (activity.EVENTS, activity.REPOS) for page in (1, 2)
            ])

    def test_only_exact_profile_repository_ref_is_excluded(self):
        for kind, payload in (
            ("PushEvent", {"ref": "refs/heads/profile-generated"}),
            ("CreateEvent", {"ref_type": "branch", "ref": "profile-generated"}),
            ("DeleteEvent", {"ref_type": "branch", "ref": "profile-generated"}),
        ):
            other = event(2, kind=kind, payload=payload,
                          repo={"id": 2, "name": "inu-codes/another-repo"})
            with self.subTest(kind=kind):
                snapshot = activity.collect(Fixture(events=[
                    event(1, kind=kind, payload=payload),
                    other, other.copy(),
                    event(3, kind=kind, payload=payload,
                          repo={"id": 3, "name": "INU-CODES/inu-codes"}),
                    event(4, kind=kind, payload=payload, actor={"login": "INU-CODES"},
                          repo=other["repo"]),
                ]), NOW)
                self.assertEqual(snapshot.counts, (0, 0, 0, 2))

    def test_rejects_invalid_or_private_data(self):
        for bad in (
            event(1, public=False), event(1, public=1), event(1, actor=[]),
            event(1, created="2026-01-29T00:00:00Z"), event(1, created="2026-01-26"),
            event(1, payload={}), event(1, type="<script>"),
            event(1, repo=None), event(1, repo={"id": 1}),
            event(1, repo={"id": True, "name": "inu-codes/example"}),
            event(1, repo={"id": 1, "name": "example"}),
            event(1, repo={"id": 1, "name": "inu-codes/example", "private": True}),
            event(1, repo={"id": 1, "name": "inu-codes/example", "visibility": "internal"}),
        ):
            with self.subTest(event=bad), self.assertRaises(ValueError):
                activity.collect(Fixture(events=[bad]), NOW)
        for bad in (
            repo(1, private=True), repo(1, private=0), repo(1, visibility="internal"),
            repo(1, stars=True), repo(1, stars=-1), repo(1, owner={"login": "another-user"}),
        ):
            with self.subTest(repo=bad), self.assertRaises(activity.InvalidData):
                activity.collect(Fixture(repos=[bad]), NOW)
        with self.assertRaises(activity.InvalidData):
            activity.collect(Fixture(events=[event(1), event(1, kind="IssueCommentEvent")]), NOW)
        with self.assertRaises(activity.InvalidData):
            activity.collect(Fixture(events=[
                event(1), event(1, repo={"id": 2, "name": "inu-codes/another-repo"}),
            ]), NOW)

    def test_both_images_deterministic_and_ignore_untrusted_fields(self):
        unwanted = '<untrusted>&"\u2603'
        fixture = Fixture(events=[event(1, kind="IssuesEvent", payload={"text": unwanted})],
                          repos=[repo(1, name=unwanted, description=unwanted)])
        with tempfile.TemporaryDirectory() as tmp:
            outputs = [Path(tmp) / name for name in ("first", "second")]
            activity.generate(outputs[0], fixture, NOW)
            activity.generate(outputs[1], Fixture(events=[event(1, kind="IssuesEvent")],
                                                 repos=[repo(1)]), NOW)
            themes = {}
            for theme in ("light", "dark"):
                filename = f"activity-{theme}.svg"
                data = (outputs[0] / filename).read_bytes()
                self.assertEqual(data, (outputs[1] / filename).read_bytes())
                self.assertNotIn(b"untrusted", data)
                activity.validate_svg(data)
                root = ET.fromstring(data)
                themes[theme] = root.find("svg:rect", NS).get("fill")
                self.assertIn("Current week partial", data.decode())
            self.assertNotEqual(themes["light"], themes["dark"])
            self.assertEqual(sorted(p.name for p in outputs[0].iterdir()),
                             ["activity-dark.svg", "activity-light.svg"])

    def test_known_zero_and_failure_preserves_existing_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp)
            valid, failed = parent / "valid", parent / "failed"
            activity.generate(valid, Fixture(), NOW)
            previous = {p.name: p.read_bytes() for p in valid.iterdir()}
            self.assertIn(b"0 public repositories, 0 stars", previous["activity-light.svg"])
            self.assertNotIn("≥0", previous["activity-light.svg"].decode())

            fixture = Fixture()
            for failure in (URLError("offline"), activity.InvalidData("invalid response")):
                def interrupted(url):
                    if url.startswith(activity.REPOS):
                        raise failure
                    return fixture(url)

                with self.assertRaises(type(failure)):
                    activity.generate(failed, interrupted, NOW)
                self.assertFalse(failed.exists())
                with self.assertRaises(activity.InvalidData):
                    activity.generate(valid, interrupted, NOW)
                self.assertEqual(previous, {p.name: p.read_bytes() for p in valid.iterdir()})

    def test_svg_rejects_active_content_and_malformed_xml(self):
        for extra in ('<script/>', '<foreignObject/>', '<g onload="bad()"/>',
                      '<rect fill="url(https://example.invalid)"/>', '<g>'):
            with self.subTest(extra=extra), self.assertRaises((activity.InvalidData, ET.ParseError)):
                activity.validate_svg(f'<svg xmlns="{activity.SVG_NS}">{extra}</svg>'.encode())

    def test_second_image_must_validate_before_staging(self):
        render = activity.render
        for data, error in (
            (b"<broken", ET.ParseError),
            (f'<svg xmlns="{activity.SVG_NS}"/>'.encode(), activity.InvalidData),
        ):
            with self.subTest(data=data), tempfile.TemporaryDirectory() as tmp, patch.object(
                activity, "render", side_effect=lambda snapshot, theme:
                    data if theme == "dark" else render(snapshot, theme)
            ):
                output = Path(tmp) / "stage"
                with self.assertRaises(error):
                    activity.generate(output, Fixture(), NOW)
                self.assertFalse(output.exists())

    def test_pair_rejects_impossible_snapshots_even_when_rendered_exactly(self):
        valid = activity.collect(Fixture(events=[event(n) for n in range(1, 301)],
                                         repos=[repo(1, activity.MAX_GITHUB_INT), repo(2, 1)]), NOW)
        activity.validate_svg_pair({theme: activity.render(valid, theme) for theme in activity.PALETTES})
        for snapshot in (
            replace(valid, weeks=tuple(week + timedelta(days=1) for week in valid.weeks)),
            replace(valid, weeks=(*valid.weeks[:3], valid.weeks[3] + timedelta(weeks=1))),
            replace(valid, capped=False),
            replace(valid, counts=(0, 0, 1, 300)),
            replace(valid, counts=(-1, 0, 0, 300)),
            replace(valid, repositories=3001),
            replace(valid, repositories=1),
            replace(valid, stars=-1),
        ):
            with self.subTest(snapshot=snapshot), self.assertRaisesRegex(
                activity.InvalidData, "Invalid generated SVG activity snapshot"
            ):
                activity.validate_svg_pair({
                    theme: activity.render(snapshot, theme) for theme in activity.PALETTES
                })

    def test_publication_week_rolls_over_at_monday_midnight_utc(self):
        sunday = datetime(2026, 2, 1, 23, 59, tzinfo=timezone.utc)
        monday = datetime(2026, 2, 2, 0, 0, tzinfo=timezone.utc)
        for current, other in ((sunday, monday), (monday, sunday)):
            with self.subTest(current=current):
                activity.validate_publication_week(activity.collect(Fixture(), current), current)
                with self.assertRaisesRegex(activity.InvalidData, "must show the current UTC week"):
                    activity.validate_publication_week(activity.collect(Fixture(), other), current)


class ProfileChecks(unittest.TestCase):
    def test_static_images_and_motion(self):
        for name in ("hero-light", "hero-dark", "selected-work-light", "selected-work-dark"):
            with self.subTest(name=name):
                root = ET.parse(ROOT / "assets" / f"{name}.svg").getroot()
                self.assertEqual(root.tag, f"{{{activity.SVG_NS}}}svg")
                self.assertTrue(root.find("svg:title", NS).text)
                for node in root.iter():
                    self.assertNotIn(node.tag.split("}")[-1], {"script", "foreignObject", "image"})
                    for attr, value in node.attrib.items():
                        self.assertNotIn(attr.lower().split("}")[-1], {"href", "src", "onload"})
                        self.assertNotIn("url(", value.lower())
                style = root.find("svg:style", NS)
                if name.startswith("hero"):
                    self.assertIn("Mobile & Web Engineer", root.find("svg:title", NS).text)
                    motion = style.text.strip()
                    self.assertTrue(motion.startswith("@media (prefers-reduced-motion: no-preference) {"))
                    self.assertEqual(motion.count("animation:"), 1)
                    self.assertNotIn("infinite", motion)
                    self.assertIsNone(root.find(".//*[@opacity]"))
                else:
                    self.assertIsNone(style)

    def test_readme_images_and_native_links(self):
        readme = (ROOT / "README.md").read_text()
        branch = "https://raw.githubusercontent.com/inu-codes/inu-codes/profile-generated/"
        for path in ("./assets/hero-dark.svg", "./assets/hero-light.svg",
                     "./assets/selected-work-dark.svg", "./assets/selected-work-light.svg",
                     branch + "activity-dark.svg", branch + "activity-light.svg"):
            self.assertIn(path, readme)
        self.assertEqual(readme.count('media="(prefers-color-scheme: dark)"'), 3)
        for url in ("https://aelios.jp/build/", "https://aelios.jp/portfolio/", "https://aelios.jp/",
                    "https://aelios.jp/#c", "https://apps.apple.com/jp/app/id6469480108"):
            self.assertIn(f"]({url})", readme)
        self.assertTrue((ROOT / "docs/PROFILE.md").is_file())

    def test_selected_work_statuses_and_themes(self):
        readme = (ROOT / "README.md").read_text()
        intro, work = readme.split("## Selected work", 1)
        work, skills = work.split("## Skills & Technologies", 1)
        skills, caption = skills.split("## Public GitHub activity", 1)
        self.assertIn("[Services](https://aelios.jp/build/) · [Portfolio](https://aelios.jp/portfolio/) · [Contact]", intro)
        for heading in ("Aelios OS", "AI agents & harness research", "Totonou Fixed Costs"):
            self.assertIn(f"### {heading}\n", work)
        changes = []
        for theme in ("light", "dark"):
            root = ET.parse(ROOT / "assets" / f"selected-work-{theme}.svg").getroot()
            title = root.find("svg:title", NS).text
            self.assertIn(f'alt="{title}"', work)
            labels = [" ".join(node.itertext()) for node in root.findall(".//svg:text", NS)]
            self.assertEqual(labels, ["In development", "Ongoing", "Shipped iPhone app",
                                      "Aelios OS", "AI agents & harness", "research", "Totonou"])
            changes.append(root.find("svg:rect", NS).get("fill"))
        self.assertNotEqual(*changes)
        for category in ("Mobile", "Web", "Backend & integration", "Tools"):
            self.assertIn(f"- **{category}**", skills)
        for phrase in ("AI-assisted work", "excludes private activity", "cannot measure human work"):
            self.assertIn(phrase, caption)

    def test_workflow_boundaries(self):
        refresh = (ROOT / ".github/workflows/profile-refresh.yml").read_text()
        ci = (ROOT / ".github/workflows/profile-ci.yml").read_text()
        generate, publish = refresh.split("\n  publish:\n")
        gate = "github.repository == 'inu-codes/inu-codes' && github.ref == 'refs/heads/main'"
        self.assertIn("cron: '23 3 * * *'", generate)
        self.assertIn("  workflow_dispatch:", generate)
        self.assertIn("cancel-in-progress: false", generate)
        self.assertIn("permissions:\n  contents: read", generate)
        self.assertIn("persist-credentials: false", generate)
        self.assertIn("ref: ${{ github.sha }}", generate)
        self.assertIn("profile_activity.py", generate)
        self.assertNotIn("contents: write", generate)
        self.assertIn(gate, generate)
        self.assertIn(gate, publish)
        self.assertIn("needs: generate", publish)
        self.assertIn("permissions:\n      contents: write", publish)
        self.assertIn("ref: ${{ github.sha }}\n          path: reviewed\n"
                      "          persist-credentials: false", publish)
        self.assertIn("ref: refs/heads/profile-generated\n          path: generated", publish)
        self.assertIn("working-directory: generated", publish)
        self.assertIn('bash ../reviewed/scripts/publish-profile-activity.sh "$RUNNER_TEMP/profile-pair"',
                      publish)
        self.assertNotIn("secrets.", refresh)
        self.assertNotIn("pull_request_target", refresh + ci)
        self.assertIn("pull_request:\n    branches: [main]", ci)
        self.assertIn("push:\n    branches: [main]", ci)
        self.assertIn("permissions:\n  contents: read", ci)
        self.assertIn("persist-credentials: false", ci)
        self.assertIn("unittest discover", ci)
        self.assertNotIn("profile_activity.py", ci)


class PublishTests(unittest.TestCase):
    branch = "refs/heads/profile-generated"
    main = "refs/heads/main"
    names = ("activity-dark.svg", "activity-light.svg")

    def setUp(self):
        self.now = datetime.now(timezone.utc)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.checkout = root / "checkout"
        self.checkout.mkdir()
        self.remote = root / "remote.git"
        self.pair = root / "pair"
        self.pair.mkdir()
        self.env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        self.env.update(GIT_ALLOW_PROTOCOL="file", GIT_CONFIG_NOSYSTEM="1",
                        GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")
        self.git("init", "--bare", "--initial-branch=main", "--template=", str(self.remote))
        self.git("init", "--initial-branch=main", "--template=")
        self.git("config", "user.name", "Offline Test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("remote", "add", "origin", str(self.remote))
        self.write_pair(self.checkout, 0)
        self.git("add", "--", *self.names)
        self.git("commit", "-m", "Initial pair")
        self.git("switch", "-c", "profile-generated")
        self.write_pair(self.checkout, 1)
        self.git("commit", "-am", "Previous pair")
        self.git("push", "origin", f"{self.main}:{self.main}", f"{self.branch}:{self.branch}")
        self.write_pair(self.pair, 2)

    def git(self, *args, bare=False):
        prefix = ["git", f"--git-dir={self.remote}"] if bare else ["git"]
        return subprocess.run(
            [*prefix, *args], cwd=self.checkout, env=self.env,
            text=True, capture_output=True, check=True,
        ).stdout.strip()

    def write_pair(self, directory, stars, *, week_offset=0):
        now = self.now + timedelta(weeks=week_offset)
        snapshot = activity.collect(Fixture(repos=[repo(1, stars)]), now)
        for theme in ("light", "dark"):
            (directory / f"activity-{theme}.svg").write_bytes(activity.render(snapshot, theme))

    def publish(self):
        return subprocess.run(
            ["/bin/bash", str(ROOT / "scripts/publish-profile-activity.sh"), str(self.pair)],
            cwd=self.checkout, env=self.env, text=True, capture_output=True,
        )

    def remote_refs(self):
        return dict(line.split()[::-1] for line in self.git("show-ref", bare=True).splitlines())

    def assert_publish_refused(self, message):
        before = self.remote_refs()
        tree = self.git("rev-parse", f"{self.branch}^{{tree}}", bare=True) if self.branch in before else None
        result = self.publish()
        self.assertEqual(self.remote_refs(), before, result.stdout + result.stderr)
        if tree is not None:
            self.assertEqual(self.git("rev-parse", f"{self.branch}^{{tree}}", bare=True), tree)
        self.assertNotEqual(result.returncode, 0)
        self.assertRegex(result.stderr, message)

    def test_unchanged_pair_keeps_local_commit_and_remote_refs(self):
        self.write_pair(self.pair, 1)
        before = self.remote_refs()
        result = self.publish()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.git("rev-parse", "HEAD"), before[self.branch])
        self.assertEqual(self.remote_refs(), before)

    def test_unchanged_pair_refuses_missing_or_moved_remote(self):
        self.write_pair(self.pair, 1)
        head = self.git("rev-parse", "HEAD")
        for update in (("-d", self.branch), (self.branch, self.main)):
            with self.subTest(update=update):
                self.git("update-ref", *update, bare=True)
                self.assert_publish_refused("The generated branch is missing or changed since checkout")
                self.assertEqual(self.git("rev-parse", "HEAD"), head)
                self.assertEqual(self.git("status", "--porcelain"), "")

    def test_changed_pair_updates_only_generated_branch_and_exact_tree(self):
        before = self.remote_refs()
        result = self.publish()
        self.assertEqual(result.returncode, 0, result.stderr)
        head = self.git("rev-parse", "HEAD")
        self.assertNotEqual(head, before[self.branch])
        self.assertEqual(self.remote_refs(), {**before, self.branch: head})
        self.assertEqual(self.git("rev-parse", f"{head}^", bare=True), before[self.branch])
        self.assertEqual(
            self.git("ls-tree", "--format=%(objectmode) %(objecttype) %(path)", head, bare=True),
            "100644 blob activity-dark.svg\n100644 blob activity-light.svg",
        )
        for name in self.names:
            self.assertEqual(self.git("rev-parse", f"{head}:{name}", bare=True),
                             self.git("hash-object", "--", str(self.pair / name)))

    def test_refuses_previous_and_future_week_pairs(self):
        head = self.git("rev-parse", "HEAD")
        for offset in (-1, 1):
            with self.subTest(week_offset=offset):
                self.write_pair(self.pair, 2, week_offset=offset)
                self.assert_publish_refused("must show the current UTC week")
                self.assertEqual(self.git("rev-parse", "HEAD"), head)
                self.assertEqual(self.git("status", "--porcelain"), "")

    def test_refuses_unchanged_previous_week_pair(self):
        self.write_pair(self.checkout, 1, week_offset=-1)
        self.git("commit", "-am", "Previous week's pair")
        self.git("push", "origin", f"HEAD:{self.branch}")
        self.write_pair(self.pair, 1, week_offset=-1)
        self.assert_publish_refused("must show the current UTC week")

    def test_refuses_stale_rerun_after_current_week_publication(self):
        result = self.publish()
        self.assertEqual(result.returncode, 0, result.stderr)
        head = self.git("rev-parse", "HEAD")
        self.assertEqual(self.remote_refs()[self.branch], head)
        self.write_pair(self.pair, 1, week_offset=-1)
        self.assert_publish_refused("must show the current UTC week")
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_refuses_missing_artifact(self):
        (self.pair / self.names[0]).unlink()
        self.assert_publish_refused("Expected exactly two SVG artifacts")

    def test_refuses_extra_artifact(self):
        (self.pair / ".extra").write_text("Unexpected artifact")
        self.assert_publish_refused("Expected exactly two SVG artifacts")

    def test_refuses_symlink_artifact(self):
        artifact = self.pair / self.names[0]
        artifact.unlink()
        artifact.symlink_to(self.checkout / self.names[0])
        self.assert_publish_refused("Expected a regular file")

    def test_refuses_invalid_svg_in_either_theme(self):
        for name in self.names:
            with self.subTest(name=name):
                self.write_pair(self.pair, 2)
                (self.pair / name).write_text(f'<svg xmlns="{activity.SVG_NS}"><script/></svg>')
                self.assert_publish_refused("Unexpected generated SVG element")

    def test_refuses_allowlisted_but_incomplete_svg(self):
        dark = self.pair / self.names[0]
        original = dark.read_bytes()
        for data, message in (
            (f'<svg xmlns="{activity.SVG_NS}"/>'.encode(), "Missing or invalid generated SVG date or number"),
            (original.replace(b">2</text>", b"></text>"), "Missing or invalid generated SVG date or number"),
            (original.replace(b">Stars received</text>", b"></text>"), "does not match the expected theme render"),
        ):
            with self.subTest(message=message, size=len(data)):
                self.assertNotEqual(data, original)
                activity.validate_svg(data)
                dark.write_bytes(data)
                head = self.git("rev-parse", "HEAD")
                self.assert_publish_refused(message)
                self.assertEqual(self.git("rev-parse", "HEAD"), head)
                self.assertEqual(self.git("status", "--porcelain"), "")

    def test_refuses_wrong_theme(self):
        (self.pair / self.names[0]).write_bytes((self.pair / self.names[1]).read_bytes())
        self.assert_publish_refused("does not match the expected theme render")
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_refuses_distinct_valid_snapshots(self):
        (self.pair / self.names[0]).write_bytes((self.checkout / self.names[0]).read_bytes())
        self.assert_publish_refused("Generated SVGs contain different activity snapshots")
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_refuses_invalid_existing_tree(self):
        (self.checkout / "extra").write_text("Unexpected tree entry")
        self.git("add", "extra")
        self.git("commit", "-m", "Unexpected tree entry")
        self.git("push", "origin", f"HEAD:{self.branch}")
        self.assert_publish_refused("Expected exactly two regular SVGs in the Git tree")

    def test_refuses_remote_moved_to_ancestor_even_though_push_can_fast_forward(self):
        self.git("update-ref", self.branch, self.main, bare=True)
        self.assert_publish_refused("The generated branch is missing or changed since checkout")

    def test_refuses_non_fast_forward(self):
        head = self.git("rev-parse", "HEAD")
        advanced = self.git("-c", "user.name=Offline Test", "-c", "user.email=test@example.invalid",
                            "commit-tree", f"{head}^{{tree}}", "-p", head, "-m", "Remote advance",
                            bare=True)
        self.git("update-ref", self.branch, advanced, bare=True)
        self.assert_publish_refused("missing or changed since checkout|fetch first|non-fast-forward")

    def test_refuses_missing_remote_branch(self):
        self.git("update-ref", "-d", self.branch, bare=True)
        self.assert_publish_refused("The generated branch is missing or changed since checkout")


if __name__ == "__main__":
    unittest.main()
