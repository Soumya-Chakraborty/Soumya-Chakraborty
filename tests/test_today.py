"""Stdlib-only tests for today.py. Run: python -m unittest discover -s tests -v"""

import datetime
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import today

REPO_ROOT = Path(__file__).resolve().parent.parent


def svg_id_text(svg_text, element_id):
    """Text of the element with `element_id` in SVG source (stats move daily,
    so tests must read the fixture value instead of hardcoding it)."""
    import re
    match = re.search(rf'id="{element_id}">([^<]*)<', svg_text)
    assert match, f"no element with id={element_id}"
    return match.group(1)


def make_edge(name, total_commits):
    """A loc_query edge; total_commits=None models an empty repository."""
    if total_commits is None:
        branch_ref = None
    else:
        branch_ref = {"target": {"history": {"totalCount": total_commits}}}
    return {"node": {"nameWithOwner": name, "defaultBranchRef": branch_ref}}


class AgeTests(unittest.TestCase):
    def test_format_plural(self):
        self.assertEqual(today.format_plural(1), "")
        self.assertEqual(today.format_plural(0), "s")
        self.assertEqual(today.format_plural(2), "s")

    def test_birthday_today(self):
        text = today.daily_readme(datetime.date.today())
        self.assertEqual(text, "0 years, 0 months, 0 days")

    def test_birthday_yesterday(self):
        text = today.daily_readme(datetime.date.today() - datetime.timedelta(days=1))
        self.assertEqual(text, "0 years, 0 months, 1 day")

    def test_accepts_datetime_birthday(self):
        text = today.daily_readme(datetime.datetime(2004, 4, 30))
        self.assertTrue(text.startswith("2"))  # years field present, no crash


class CacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_cache_dir = today.CACHE_DIR
        today.CACHE_DIR = Path(self.tmp.name) / "cache"
        today.CACHE_DIR.mkdir(parents=True)

    def tearDown(self):
        today.CACHE_DIR = self.old_cache_dir
        self.tmp.cleanup()

    def write_seed_cache(self, rows):
        today.CACHE_DIR.mkdir(parents=True, exist_ok=True)
        lines = ["# a comment\n"] + [
            f"{today.repo_hash(name)} {total} {my} {add} {dele}\n"
            for name, total, my, add, dele in rows
        ]
        today.cache_path().write_text("".join(lines), encoding="utf-8")

    def test_matches_by_hash_not_position(self):
        # Cache order is the reverse of API order; rows must still match.
        self.write_seed_cache([
            ("me/beta", 5, 3, 300, 30),
            ("me/alpha", 10, 7, 700, 70),
        ])
        edges = [make_edge("me/alpha", 10), make_edge("me/beta", 5)]
        with mock.patch.object(today, "recursive_loc") as scan:
            totals, cached = today.cache_builder(edges, "USERID")
        scan.assert_not_called()
        self.assertTrue(cached)
        self.assertEqual(totals, [1000, 100, 900, 10])

    def test_rescans_only_changed_repo(self):
        self.write_seed_cache([("me/alpha", 10, 7, 700, 70)])
        edges = [make_edge("me/alpha", 12)]
        with mock.patch.object(today, "recursive_loc", return_value=(90, 9, 9)) as scan:
            totals, cached = today.cache_builder(edges, "USERID")
        scan.assert_called_once_with("me", "alpha", "USERID")
        self.assertFalse(cached)
        self.assertEqual(totals, [90, 9, 81, 9])
        # Cache file now records the new total + counts.
        _comments, entries = today.read_cache()
        self.assertEqual(entries[today.repo_hash("me/alpha")], (12, 9, 90, 9))

    def test_failed_rescan_keeps_previous_values(self):
        self.write_seed_cache([("me/alpha", 10, 7, 700, 70)])
        edges = [make_edge("me/alpha", 12)]
        with mock.patch.object(today, "recursive_loc", side_effect=RuntimeError("502")):
            totals, _cached = today.cache_builder(edges, "USERID")
        self.assertEqual(totals, [700, 70, 630, 7])  # previous values preserved
        # Old commit total retained so the next run retries the rescan.
        _comments, entries = today.read_cache()
        self.assertEqual(entries[today.repo_hash("me/alpha")], (10, 7, 700, 70))

    def test_no_repos_from_api_preserves_cache(self):
        self.write_seed_cache([("me/alpha", 10, 7, 700, 70)])
        with self.assertRaises(RuntimeError):
            today.cache_builder([], "USERID")
        _comments, entries = today.read_cache()
        self.assertEqual(entries[today.repo_hash("me/alpha")], (10, 7, 700, 70))

    def test_shrunk_visible_repos_preserve_cache(self):
        # Regression: with a limited token the visible repo list shrank
        # 88 -> 58 and the bot committed the truncated cache/totals.
        self.write_seed_cache([
            (f"me/repo{i}", 1, 1, 10, 1) for i in range(10)
        ])
        edges = [make_edge("me/repo0", 1)]
        with mock.patch.object(today, "recursive_loc", return_value=(0, 0, 0)):
            with self.assertRaises(RuntimeError):
                today.cache_builder(edges, "USERID")
        _comments, entries = today.read_cache()
        self.assertEqual(len(entries), 10)  # untouched

    def test_empty_and_new_repos(self):
        edges = [make_edge("me/empty", None), make_edge("me/new", 2)]
        with mock.patch.object(today, "recursive_loc", return_value=(5, 1, 2)):
            totals, _cached = today.cache_builder(edges, "USERID")
        self.assertEqual(totals, [5, 1, 4, 2])

    def test_malformed_cache_lines_do_not_crash(self):
        today.cache_path().write_text(
            "garbage line\n\n"
            f"{today.repo_hash('me/alpha')} 10 7 700 70\n",
            encoding="utf-8",
        )
        totals, cached = today.cache_builder([make_edge("me/alpha", 10)], "USERID")
        self.assertTrue(cached)
        self.assertEqual(totals, [700, 70, 630, 7])


class RecursiveLocTests(unittest.TestCase):
    def page(self, commits, has_next=False, cursor=None):
        history = {
            "edges": [{"node": c} for c in commits],
            "pageInfo": {"hasNextPage": has_next, "endCursor": cursor},
        }
        return {"repository": {"defaultBranchRef": {"target": {"history": history}}}}

    def test_skips_commits_without_linked_author(self):
        pages = [self.page([
            {"author": None, "additions": 10, "deletions": 1},
            {"author": {"user": None}, "additions": 20, "deletions": 2},
            {"author": {"user": {"id": "OTHER"}}, "additions": 40, "deletions": 4},
            {"author": {"user": {"id": "ME"}}, "additions": 100, "deletions": 10},
        ])]
        with mock.patch.object(today, "graphql", side_effect=pages):
            result = today.recursive_loc("me", "repo", "ME")
        self.assertEqual(result, (100, 10, 1))

    def test_empty_repo_returns_zero_tuple(self):
        with mock.patch.object(today, "graphql",
                               return_value={"repository": {"defaultBranchRef": None}}):
            self.assertEqual(today.recursive_loc("me", "empty", "ME"), (0, 0, 0))

    def test_pagination_accumulates(self):
        mine = {"author": {"user": {"id": "ME"}}, "additions": 3, "deletions": 1}
        pages = [self.page([mine], has_next=True, cursor="C1"), self.page([mine])]
        with mock.patch.object(today, "graphql", side_effect=pages) as call:
            result = today.recursive_loc("me", "repo", "ME")
        self.assertEqual(result, (6, 2, 2))
        self.assertEqual(call.call_args_list[1].args[1]["cursor"], "C1")


class GraphQLTests(unittest.TestCase):
    def fake_response(self, status, payload, text=""):
        response = mock.Mock()
        response.status_code = status
        response.json.return_value = payload
        response.text = text or str(payload)
        response.headers = {}
        return response

    def test_errors_without_data_raise(self):
        response = self.fake_response(200, {"data": None, "errors": [{"message": "Bad credentials"}]})
        with mock.patch.object(today.SESSION, "post", return_value=response):
            with self.assertRaises(RuntimeError):
                today.graphql("query{}", {}, "user_getter", "user_getter")

    def test_forbidden_partial_data_raises(self):
        # Regression: the Actions GITHUB_TOKEN gets FORBIDDEN partial data
        # (stargazers: null). Treating that as data wrote 0 stars.
        payload = {
            "data": {"user": {"repositories": {"edges": [
                {"node": {"stargazers": None}}]}}},
            "errors": [{"type": "FORBIDDEN", "message": "Resource not accessible by integration"}],
        }
        response = self.fake_response(200, payload)
        with mock.patch.object(today.SESSION, "post", return_value=response):
            with self.assertRaises(RuntimeError):
                today.graphql("query{}", {}, "graph_repos_stars", "graph_repos_stars")

    def test_non_forbidden_partial_data_is_returned(self):
        payload = {"data": {"user": {"id": "X"}},
                   "errors": [{"type": "NOT_FOUND", "message": "not here"}]}
        response = self.fake_response(200, payload)
        with mock.patch.object(today.SESSION, "post", return_value=response):
            self.assertEqual(
                today.graphql("query{}", {}, "user_getter", "user_getter"),
                {"user": {"id": "X"}},
            )

    def test_http_error_raises_with_status(self):
        response = self.fake_response(401, {}, text="Bad credentials")
        with mock.patch.object(today.SESSION, "post", return_value=response):
            with self.assertRaises(RuntimeError) as ctx:
                today.graphql("query{}", {}, "user_getter", "user_getter")
        self.assertIn("401", str(ctx.exception))


class SvgTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.svg = Path(self.tmp.name) / "light_mode.svg"
        shutil.copy(REPO_ROOT / "light_mode.svg", self.svg)

    def tearDown(self):
        self.tmp.cleanup()

    def test_none_value_preserves_existing_stat(self):
        before = self.svg.read_text(encoding="utf-8")
        commit_before = svg_id_text(before, "commit_data")
        changed = today.svg_overwrite(str(self.svg), {"commit_data": None, "star_data": "999"})
        self.assertTrue(changed)
        after = self.svg.read_text(encoding="utf-8")
        self.assertEqual(svg_id_text(after, "commit_data"), commit_before)  # untouched
        self.assertEqual(svg_id_text(after, "star_data"), "999")            # updated
        self.assertNotEqual(before, after)

    def test_no_change_leaves_file_untouched(self):
        before = self.svg.read_text(encoding="utf-8")
        changed = today.svg_overwrite(str(self.svg), {"commit_data": None})
        self.assertFalse(changed)
        self.assertEqual(self.svg.read_text(encoding="utf-8"), before)


class DummyModeTests(unittest.TestCase):
    """Regression test: without a token the script must update the age only,
    never overwrite the published stats with 0."""

    def test_main_without_token_preserves_stats(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("light_mode.svg", "dark_mode.svg"):
                shutil.copy(REPO_ROOT / name, Path(tmp) / name)
            old_cwd = os.getcwd()
            os.chdir(tmp)
            try:
                with mock.patch.object(today, "ACCESS_TOKEN", ""):
                    exit_code = today.main()
            finally:
                os.chdir(old_cwd)
            self.assertEqual(exit_code, 0)
            text = (Path(tmp) / "light_mode.svg").read_text(encoding="utf-8")
            expected = svg_id_text(
                (REPO_ROOT / "light_mode.svg").read_text(encoding="utf-8"), "commit_data")
            self.assertEqual(svg_id_text(text, "commit_data"), expected)
            self.assertNotEqual(svg_id_text(text, "commit_data"), "0")


class RepoStarsTests(unittest.TestCase):
    def test_unknown_count_type_rejected(self):
        with self.assertRaises(ValueError):
            today.graph_repos_stars("bogus", ["OWNER"])


if __name__ == "__main__":
    unittest.main()
