#!/usr/bin/env python3
"""Regenerate the neofetch-style profile SVGs (dark_mode.svg / light_mode.svg).

Reads public GitHub stats via the GraphQL API, caches per-repository lines of
code in cache/<sha256(username)>.txt so unchanged repositories are not
rescanned, and rewrites only the stat values inside the SVG files.

Configuration (environment variables):
    ACCESS_TOKEN  Token used for the GitHub API. Falls back to GH_TOKEN and
                  then GITHUB_TOKEN (set automatically by GitHub Actions), so
                  no personal secret is required for the scheduled run.
                  A personal fine-grained token additionally sees
                  COLLABORATOR / ORGANIZATION_MEMBER repositories.
    USER_NAME     GitHub login to report on (default: Soumya-Chakraborty).
    BIRTH_DATE    Birthday as YYYY-MM-DD for the "Uptime" line
                  (default: 2004-04-30).

Failure policy: a failed section never overwrites the previous SVG value
with 0 and never discards a previously cached repository row. Warnings are
printed and the remaining sections are still updated.
"""

import datetime
import hashlib
import os
import time
from pathlib import Path

import requests
from dateutil import relativedelta
from lxml import etree

API_URL = "https://api.github.com/graphql"
ACCESS_TOKEN = (
    os.environ.get("ACCESS_TOKEN")
    or os.environ.get("GH_TOKEN")
    or os.environ.get("GITHUB_TOKEN")
    or ""
)
USER_NAME = os.environ.get("USER_NAME") or "Soumya-Chakraborty"
DEFAULT_BIRTH_DATE = datetime.date(2004, 4, 30)
CACHE_DIR = Path("cache")
DEFAULT_COMMENT = "This line is a comment block. Write whatever you want here.\n"
REQUEST_TIMEOUT = 30  # seconds; a hung request must not hang the whole job
MAX_ATTEMPTS = 4
RETRYABLE_STATUSES = {429, 500, 502, 503, 504}

HEADERS = {"Authorization": f"Bearer {ACCESS_TOKEN}"} if ACCESS_TOKEN else {}
SESSION = requests.Session()
SESSION.headers.update(HEADERS)

QUERY_COUNT = {
    "user_getter": 0,
    "follower_getter": 0,
    "graph_repos_stars": 0,
    "recursive_loc": 0,
    "loc_query": 0,
}


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def query_count(funct_id):
    """Counts how many times the GitHub GraphQL API is called."""
    if funct_id in QUERY_COUNT:
        QUERY_COUNT[funct_id] += 1


def format_plural(unit):
    """Return 's' unless unit is exactly 1 (e.g. 'day' + format_plural(1) == 'day')."""
    return "s" if unit != 1 else ""


def birth_date():
    raw = os.environ.get("BIRTH_DATE", "").strip()
    if not raw:
        return DEFAULT_BIRTH_DATE
    try:
        return datetime.date.fromisoformat(raw)
    except ValueError:
        print(f"Warning: BIRTH_DATE={raw!r} is not YYYY-MM-DD; using {DEFAULT_BIRTH_DATE}.")
        return DEFAULT_BIRTH_DATE


def daily_readme(birthday=None):
    """Length of time since `birthday`, e.g. '22 years, 7 months, 20 days'."""
    if birthday is None:
        birthday = birth_date()
    if isinstance(birthday, datetime.datetime):
        birthday = birthday.date()
    diff = relativedelta.relativedelta(datetime.date.today(), birthday)
    cake = " 🎂" if diff.months == 0 and diff.days == 0 and diff.years > 0 else ""
    return "{} {}, {} {}, {} {}{}".format(
        diff.years, "year" + format_plural(diff.years),
        diff.months, "month" + format_plural(diff.months),
        diff.days, "day" + format_plural(diff.days),
        cake,
    )


def warn(message):
    print(f"Warning: {message}")


# --------------------------------------------------------------------------
# GitHub GraphQL API
# --------------------------------------------------------------------------

def graphql(query, variables, counter_key, func_name):
    """POST a GraphQL query with timeout and retries; return the `data` dict.

    Raises RuntimeError with a readable message on HTTP failure, on a
    GraphQL `errors` payload without data, or after exhausting retries.
    """
    query_count(counter_key)
    last_error = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            response = SESSION.post(
                API_URL,
                json={"query": query, "variables": variables},
                timeout=REQUEST_TIMEOUT,
            )
        except requests.RequestException as exc:  # timeout, DNS, connection reset...
            last_error = exc
            if attempt < MAX_ATTEMPTS:
                time.sleep(min(2 ** attempt, 30))
                continue
            break

        status = response.status_code
        rate_limited = status == 403 and (
            "rate limit" in response.text.lower() or "Retry-After" in response.headers
        )
        if status in RETRYABLE_STATUSES or rate_limited:
            last_error = RuntimeError(f"HTTP {status}: {response.text[:300]}")
            if attempt < MAX_ATTEMPTS:
                retry_after = response.headers.get("Retry-After", "")
                delay = int(retry_after) if retry_after.isdigit() else 2 ** attempt
                time.sleep(min(delay, 60))
                continue
            break
        if status != 200:
            raise RuntimeError(f"{func_name} failed with HTTP {status}: {response.text[:500]}")

        payload = response.json()
        errors = payload.get("errors") or []
        data = payload.get("data")
        if errors:
            first = "; ".join(
                str(err.get("message", err)) if isinstance(err, dict) else str(err)
                for err in errors[:2]
            )
            forbidden = [
                err for err in errors
                if isinstance(err, dict) and err.get("type") == "FORBIDDEN"
            ]
            if forbidden:
                # e.g. the Actions GITHUB_TOKEN ("integration") cannot read
                # stargazers: the affected fields come back null, so the
                # partial data must not be treated as real zeroes. Fail the
                # section instead; the caller preserves the previous value.
                raise RuntimeError(
                    f"{func_name}: token lacks access to requested fields "
                    f"({len(errors)} FORBIDDEN/partial errors, first: {first}). "
                    "Add an ACCESS_TOKEN secret for full stats."
                )
            if data is None:
                raise RuntimeError(f"{func_name} GraphQL errors: {errors[:2]}")
            warn(f"{func_name} returned partial data ({len(errors)} errors, first: {first})")
        if data is None:
            raise RuntimeError(f"{func_name} returned no data: {payload}")
        return data
    raise RuntimeError(f"{func_name} failed after {MAX_ATTEMPTS} attempts: {last_error}")


def _require_user(data, func_name):
    user = (data or {}).get("user")
    if user is None:
        raise RuntimeError(f"{func_name}: user {USER_NAME!r} not found in API response")
    return user


def user_getter(username):
    """Return (user_id, createdAt) for `username`."""
    query = """
    query($login: String!){
        user(login: $login) {
            id
            createdAt
        }
    }"""
    data = graphql(query, {"login": username}, "user_getter", "user_getter")
    user = _require_user(data, "user_getter")
    return user.get("id"), user.get("createdAt")


def follower_getter(username):
    """Return the number of followers of `username`."""
    query = """
    query($login: String!){
        user(login: $login) {
            followers {
                totalCount
            }
        }
    }"""
    data = graphql(query, {"login": username}, "follower_getter", "follower_getter")
    user = _require_user(data, "follower_getter")
    return int((user.get("followers") or {}).get("totalCount") or 0)


def graph_repos_stars(count_type, owner_affiliation, cursor=None):
    """Return total repo count ('repos') or total stars ('stars'), paginating
    through every page (100 repos at a time) instead of only the first page."""
    if count_type not in ("repos", "stars"):
        raise ValueError(f"count_type must be 'repos' or 'stars', got {count_type!r}")
    query = """
    query ($owner_affiliation: [RepositoryAffiliation], $login: String!, $cursor: String) {
        user(login: $login) {
            repositories(first: 100, after: $cursor, ownerAffiliations: $owner_affiliation) {
                totalCount
                edges {
                    node {
                        ... on Repository {
                            nameWithOwner
                            stargazers {
                                totalCount
                            }
                        }
                    }
                }
                pageInfo {
                    endCursor
                    hasNextPage
                }
            }
        }
    }"""
    total_repos = 0
    total_stars = 0
    while True:
        variables = {"owner_affiliation": owner_affiliation, "login": USER_NAME, "cursor": cursor}
        data = graphql(query, variables, "graph_repos_stars", "graph_repos_stars")
        repositories = _require_user(data, "graph_repos_stars").get("repositories") or {}
        total_repos = int(repositories.get("totalCount") or 0)
        total_stars += stars_counter(repositories.get("edges") or [])
        page_info = repositories.get("pageInfo") or {}
        if not page_info.get("hasNextPage"):
            break
        cursor = page_info.get("endCursor")
    return total_repos if count_type == "repos" else total_stars


def stars_counter(edges):
    """Count total stars in the given repository edges."""
    total = 0
    for edge in edges:
        node = (edge or {}).get("node") or {}
        total += int(((node.get("stargazers") or {}).get("totalCount")) or 0)
    return total


def repo_total_commits(node):
    """Commit count on the default branch, or None for an empty repository."""
    branch_ref = (node or {}).get("defaultBranchRef")
    if not branch_ref:
        return None
    target = branch_ref.get("target") or {}
    history = target.get("history")
    if history is None:
        return None
    total = history.get("totalCount")
    return int(total) if total is not None else None


def recursive_loc(owner, repo_name, owner_id):
    """Return (additions, deletions, my_commits) for one repository.

    Pages through the default-branch history (100 commits at a time) and
    only counts commits whose author is the user with id `owner_id`.
    Empty repositories return (0, 0, 0). Commits with no linked GitHub
    author (author/user is null) are skipped instead of crashing.
    """
    query = """
    query ($repo_name: String!, $owner: String!, $cursor: String) {
        repository(name: $repo_name, owner: $owner) {
            defaultBranchRef {
                target {
                    ... on Commit {
                        history(first: 100, after: $cursor) {
                            edges {
                                node {
                                    author {
                                        user {
                                            id
                                        }
                                    }
                                    deletions
                                    additions
                                }
                            }
                            pageInfo {
                                endCursor
                                hasNextPage
                            }
                        }
                    }
                }
            }
        }
    }"""
    additions = 0
    deletions = 0
    my_commits = 0
    cursor = None
    while True:
        variables = {"repo_name": repo_name, "owner": owner, "cursor": cursor}
        data = graphql(query, variables, "recursive_loc", "recursive_loc")
        repository = data.get("repository")
        if repository is None:
            raise RuntimeError(f"repository {owner}/{repo_name} not found in API response")
        branch_ref = repository.get("defaultBranchRef")
        if not branch_ref:  # empty repository
            return 0, 0, 0
        history = ((branch_ref.get("target") or {}).get("history")) or {}
        for edge in history.get("edges") or []:
            commit = (edge or {}).get("node") or {}
            author = commit.get("author") or {}
            author_user = author.get("user") or {}
            if author_user.get("id") == owner_id:
                my_commits += 1
                additions += int(commit.get("additions") or 0)
                deletions += int(commit.get("deletions") or 0)
        page_info = history.get("pageInfo") or {}
        if not page_info.get("hasNextPage"):
            return additions, deletions, my_commits
        cursor = page_info.get("endCursor")


def loc_query(owner_affiliation):
    """Return all repository edges for the affiliations, paginating 60 at a
    time (larger pages risk 502 timeouts). Each node carries `nameWithOwner`
    and its default-branch history `totalCount` (None when empty)."""
    query = """
    query ($owner_affiliation: [RepositoryAffiliation], $login: String!, $cursor: String) {
        user(login: $login) {
            repositories(first: 60, after: $cursor, ownerAffiliations: $owner_affiliation) {
                edges {
                    node {
                        ... on Repository {
                            nameWithOwner
                            defaultBranchRef {
                                target {
                                    ... on Commit {
                                        history {
                                            totalCount
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
                pageInfo {
                    endCursor
                    hasNextPage
                }
            }
        }
    }"""
    edges = []
    cursor = None
    while True:
        variables = {"owner_affiliation": owner_affiliation, "login": USER_NAME, "cursor": cursor}
        data = graphql(query, variables, "loc_query", "loc_query")
        repositories = _require_user(data, "loc_query").get("repositories") or {}
        edges.extend(repositories.get("edges") or [])
        page_info = repositories.get("pageInfo") or {}
        if not page_info.get("hasNextPage"):
            return edges
        cursor = page_info.get("endCursor")


# --------------------------------------------------------------------------
# LOC cache (cache/<sha256(username)>.txt)
# Format: preserved comment lines, then one line per repository:
#   <sha256(nameWithOwner)> <total_commits> <my_commits> <additions> <deletions>
# --------------------------------------------------------------------------

def cache_path():
    digest = hashlib.sha256(USER_NAME.encode("utf-8")).hexdigest()
    return CACHE_DIR / f"{digest}.txt"


def repo_hash(name_with_owner):
    return hashlib.sha256(name_with_owner.encode("utf-8")).hexdigest()


def read_cache():
    """Return (comment_lines, {repo_hash: (total, my, additions, deletions)}).

    Malformed lines are treated as comments rather than crashing the run.
    """
    comments = []
    entries = {}
    path = cache_path()
    if not path.exists():
        return comments, entries
    for raw_line in path.read_text(encoding="utf-8").splitlines(keepends=True):
        parts = raw_line.split()
        parsed = None
        if len(parts) == 5 and len(parts[0]) == 64:
            try:
                int(parts[0], 16)
                parsed = tuple(int(value) for value in parts[1:])
            except ValueError:
                parsed = None
        if parsed is not None:
            entries[parts[0]] = parsed
        else:
            comments.append(raw_line if raw_line.endswith("\n") else raw_line + "\n")
    return comments, entries


def write_cache(comments, rows):
    """Write comments + (hash, total, my, additions, deletions) rows atomically."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    if not comments:
        comments = [DEFAULT_COMMENT] * 7
    lines = list(comments)
    lines.extend(
        f"{digest} {total} {my} {additions} {deletions}\n"
        for digest, total, my, additions, deletions in rows
    )
    path = cache_path()
    tmp_path = path.with_suffix(".txt.tmp")
    tmp_path.write_text("".join(lines), encoding="utf-8")
    os.replace(tmp_path, path)


def cache_builder(edges, owner_id):
    """Return ([additions, deletions, net, my_commits], all_cached).

    Repositories are matched to cache rows by hash, not by position, so a
    reordered / inserted / deleted repository cannot silently misalign the
    cache. Only repositories whose commit count changed are rescanned; the
    cache file is rewritten after every rescan so progress survives a
    crash or timeout. A repository whose rescan fails keeps its previous
    cached values (the row keeps the old commit total, so the next run
    retries it) instead of being zeroed out.
    """
    comments, entries = read_cache()
    if not edges:
        # An empty API response (bad token, outage) must not wipe the cache.
        raise RuntimeError("loc_query returned no repositories; cache/SVG values preserved")
    # Valid (name, digest, total_commits) triples in API order.
    repos = []
    seen_digests = set()
    for edge in edges:
        node = (edge or {}).get("node") or {}
        name_with_owner = node.get("nameWithOwner") or ""
        if not name_with_owner:
            continue
        digest = repo_hash(name_with_owner)
        if digest in seen_digests:  # pagination overlap when repos change mid-scan
            continue
        seen_digests.add(digest)
        repos.append((name_with_owner, digest, repo_total_commits(node)))
    if entries and len(repos) < 0.9 * len(entries):
        # The token can see far fewer repositories than the cache knows
        # (e.g. the Actions GITHUB_TOKEN vs a personal token): updating
        # would drop the unseen rows and crater the totals. Preserve the
        # cache and SVG values instead; delete the cache file to force a
        # rebuild from the currently visible repositories.
        raise RuntimeError(
            f"only {len(repos)} repositories visible vs {len(entries)} cached; "
            "token may lack access to all repositories (add an ACCESS_TOKEN "
            "secret) -- preserving cache and SVG values"
        )
    rows = []
    all_cached = True
    for index, (name_with_owner, digest, total_commits) in enumerate(repos):
        old = entries.get(digest)
        if total_commits is None:  # empty repository
            rows.append((digest, 0, 0, 0, 0))
            continue
        if old is not None and old[0] == total_commits:
            rows.append((digest,) + old)
            continue
        all_cached = False
        owner, _, repo_name = name_with_owner.partition("/")
        try:
            additions, deletions, my_commits = recursive_loc(owner, repo_name, owner_id)
            rows.append((digest, total_commits, my_commits, additions, deletions))
        except Exception as exc:  # keep going: one bad repo must not kill the run
            if old is not None:
                warn(f"LOC scan failed for {name_with_owner}: {exc} "
                     "(keeping previously cached values)")
            else:
                warn(f"LOC scan failed for {name_with_owner}: {exc} "
                     "(counted as 0 for now)")
            # Keep the old commit total so the next run retries this repo;
            # with no old row, 0 != total_commits has the same retry effect.
            rows.append((digest,) + old if old is not None else (digest, 0, 0, 0, 0))
        # Save progress now (rescanned rows + previous rows for repos not
        # yet processed) so a crash/timeout cannot lose completed work or
        # discard still-valid cached rows.
        pending = [
            (pending_digest,) + entries[pending_digest]
            for _name, pending_digest, _total in repos[index + 1:]
            if pending_digest in entries
        ]
        write_cache(comments, rows + pending)
    if not all_cached:
        write_cache(comments, rows)
    # Rows for repositories no longer visible are dropped (deleted / access lost).
    totals = [0, 0, 0, 0]
    for _, _total, my_commits, additions, deletions in rows:
        totals[0] += additions
        totals[1] += deletions
        totals[3] += my_commits
    totals[2] = totals[0] - totals[1]
    return totals, all_cached


# --------------------------------------------------------------------------
# SVG writing
# --------------------------------------------------------------------------

def svg_overwrite(filename, values):
    """Update stat elements in an SVG file.

    `values` maps element id -> text. A value of None (or a missing key)
    leaves the existing text untouched, so a failed API call preserves the
    previous stat instead of writing 0. The file is only rewritten when a
    value actually changes. Dot-leader alignment from the original template
    is intentionally not adjusted: in these SVGs every value is absolutely
    positioned (x=640/650) and there are no `*_dots` elements to resize.
    """
    path = Path(filename)
    tree = etree.parse(str(path))
    root = tree.getroot()
    changed = False
    for element_id, new_text in (values or {}).items():
        if new_text is None:
            continue
        new_text = str(new_text)
        element = root.find(f".//*[@id='{element_id}']")
        if element is not None and element.text != new_text:
            element.text = new_text
            changed = True
    if changed:
        tmp_path = path.with_suffix(".svg.tmp")
        tree.write(str(tmp_path), encoding="utf-8", xml_declaration=True)
        os.replace(tmp_path, path)
    return changed


def format_number(value):
    return f"{int(value):,}"


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def perf_counter(funct, *args):
    """Run `funct(*args)`, returning (result, elapsed_seconds)."""
    start = time.perf_counter()
    return funct(*args), time.perf_counter() - start


def main():
    age_data = daily_readme()
    values = {"age_data": age_data}
    print(f"User: {USER_NAME}")
    print(f"API token configured: {'yes' if ACCESS_TOKEN else 'no'}")

    if not ACCESS_TOKEN:
        # Never wipe the published stats: only the age can be computed
        # without the API, everything else keeps its previous SVG value.
        warn("no ACCESS_TOKEN / GH_TOKEN / GITHUB_TOKEN set; "
             "updating age only and preserving existing stats")
        svg_overwrite("dark_mode.svg", values)
        svg_overwrite("light_mode.svg", values)
        return 0

    owner_id = None
    try:
        owner_id, _created_at = perf_counter(user_getter, USER_NAME)[0]
        print(f"Resolved user id: {owner_id}")
    except Exception as exc:
        warn(f"could not resolve user {USER_NAME}: {exc}")

    # Lines of code + commits (needs the user id to attribute commits).
    if owner_id is not None:
        try:
            edges, _ = perf_counter(
                loc_query, ["OWNER", "COLLABORATOR", "ORGANIZATION_MEMBER"]
            )
            (loc_add, loc_del, loc_net, commit_data), cached = cache_builder(edges, owner_id)
            values.update({
                "loc_data": format_number(loc_net),
                "loc_add": format_number(loc_add),
                "loc_del": format_number(loc_del),
                "commit_data": format_number(commit_data),
            })
            print(f"LOC scan: {'cached' if cached else 'updated'} "
                  f"({len(edges)} repositories)")
        except Exception as exc:
            warn(f"lines-of-code scan failed: {exc} (keeping previous SVG values)")

    for label, func_name, args, element_id in [
        ("stars", graph_repos_stars, ("stars", ["OWNER"]), "star_data"),
        ("repos", graph_repos_stars, ("repos", ["OWNER"]), "repo_data"),
        ("contributed repos", graph_repos_stars,
         ("repos", ["OWNER", "COLLABORATOR", "ORGANIZATION_MEMBER"]), "contrib_data"),
        ("followers", follower_getter, (USER_NAME,), "follower_data"),
    ]:
        try:
            result, elapsed = perf_counter(func_name, *args)
            values[element_id] = format_number(result)
            print(f"{label}: {format_number(result)} ({elapsed:.2f} s)")
        except Exception as exc:
            warn(f"{label} lookup failed: {exc} (keeping previous SVG value)")

    svg_overwrite("dark_mode.svg", values)
    svg_overwrite("light_mode.svg", values)

    print(f"Total GitHub GraphQL API calls: {sum(QUERY_COUNT.values())}")
    for funct_name, count in QUERY_COUNT.items():
        print(f"   {funct_name}: {count}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
