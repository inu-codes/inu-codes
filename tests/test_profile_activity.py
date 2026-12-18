from datetime import datetime, timezone
from email.message import Message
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
        snapshot = activity.collect(fixture, NOW)
        self.assertTrue(snapshot.capped)
        self.assertEqual(snapshot.counts, (0, 0, 0, 299))
        self.assertEqual(fixture.calls[:3], [f"{activity.EVENTS}&page={page}" for page in (1, 2, 3)])
        self.assertNotIn(f"{activity.EVENTS}&page=4", fixture.calls)
        chart = activity.render(snapshot, "dark").decode()
        self.assertIn("≥299", chart)
        self.assertIn("≥0", chart)
        self.assertIn("300-event cap reached", chart)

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
            ([], "malformed"),
        ]:
            with self.subTest(header=header), self.assertRaises(activity.InvalidData):
                fixture = Fixture()
                fixture.pages[f"{activity.REPOS}&page=1"] = rows, header
                activity.collect(fixture, NOW)

    def test_rejects_invalid_or_private_data(self):
        for bad in (
            event(1, public=False), event(1, public=1), event(1, actor=[]),
            event(1, created="2026-01-29T00:00:00Z"), event(1, created="2026-01-26"),
            event(1, payload={}), event(1, type="<script>"),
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
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            activity, "render", side_effect=lambda snapshot, theme:
                b"<broken" if theme == "dark" else render(snapshot, theme)
        ):
            output = Path(tmp) / "stage"
            with self.assertRaises(ET.ParseError):
                activity.generate(output, Fixture(), NOW)
            self.assertFalse(output.exists())


class ProfileChecks(unittest.TestCase):
    def test_static_images_and_motion(self):
        for name in ("hero-light", "hero-dark", "totonou", "selected-work-light", "selected-work-dark"):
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
        self.assertIn("ref: refs/heads/profile-generated", publish)
        self.assertIn("verify_tree HEAD", publish)
        self.assertIn('verify_tree "$(git write-tree)"', publish)
        self.assertIn("git add -- activity-light.svg activity-dark.svg", publish)
        self.assertIn("'') exit 0 ;;", publish)
        self.assertIn("push origin HEAD:refs/heads/profile-generated", publish)
        self.assertNotIn("--force", publish)
        self.assertNotIn("secrets.", refresh)
        self.assertNotIn("pull_request_target", refresh + ci)
        self.assertIn("pull_request:\n    branches: [main]", ci)
        self.assertIn("push:\n    branches: [main]", ci)
        self.assertIn("permissions:\n  contents: read", ci)
        self.assertIn("persist-credentials: false", ci)
        self.assertIn("unittest discover", ci)
        self.assertNotIn("profile_activity.py", ci)

    def test_push_hook_rejects_missing_moved_and_wrong_refs(self):
        workflow = (ROOT / ".github/workflows/profile-refresh.yml").read_text()
        hook = workflow.split('<<\'HOOK\'\n', 1)[1].split("\n          HOOK", 1)[0]
        hook = "\n".join(line[10:] for line in hook.splitlines())
        base = "1" * 40
        for remote, oid, ok in (
            ("refs/heads/profile-generated", base, True),
            ("refs/heads/profile-generated", "0" * 40, False),
            ("refs/heads/profile-generated", "2" * 40, False),
            ("refs/heads/main", base, False),
        ):
            with self.subTest(remote=remote, oid=oid):
                result = subprocess.run(
                    ["/bin/bash", "-c", hook], env={"PROFILE_BASE": base},
                    input=f"HEAD {'3' * 40} {remote} {oid}\n", text=True, capture_output=True,
                )
                self.assertEqual(result.returncode == 0, ok)


if __name__ == "__main__":
    unittest.main()
