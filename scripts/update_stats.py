#!/usr/bin/env python3
"""Build aggregate commit statistics across every repository the token can read.

This repository and its Actions logs are public, so nothing written or printed
here may contain a repository name, organization name or commit message.
"""
import http.client
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "assets"
LOGIN = "chiennv-amcolab"
# Author emails of mine that are not linked to LOGIN.
EXTRA_EMAILS = ["chienbn9x@gmail.com", "chienmac@Chiens-MacBook-Pro.local"]
# Larger commits are treated as imports or generated files and left out of line counts.
BULK_LINES = 10_000
LOCAL_TZ = timezone(timedelta(hours=7))
TOP_LANGUAGES = 6


def get_token():
    token = os.environ.get("STATS_TOKEN", "").strip()
    if token:
        return token
    if os.environ.get("GITHUB_ACTIONS"):
        sys.exit("STATS_TOKEN secret is not set.")
    return subprocess.check_output(["gh", "auth", "token"], text=True).strip()


TOKEN = get_token()


def graphql(query, **variables):
    body = json.dumps({"query": query, "variables": variables}).encode()
    request = urllib.request.Request(
        "https://api.github.com/graphql",
        data=body,
        headers={"Authorization": f"bearer {TOKEN}", "User-Agent": "profile-stats"},
    )
    reason = "unknown"
    for attempt in range(4):
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                payload = json.load(response)
            if not payload.get("errors"):
                return payload["data"]
            # Error messages can name private repositories: report the type only.
            reason = ", ".join(sorted({e.get("type", "GRAPHQL_ERROR") for e in payload["errors"]}))
        except urllib.error.HTTPError as error:
            reason = f"HTTP {error.code}"
            if error.code == 401:
                break
        except (OSError, http.client.HTTPException, json.JSONDecodeError):
            reason = "network error"
        time.sleep(5 * 2**attempt)
    sys.exit(f"GitHub API request failed: {reason}")


def paginate(query, path, **variables):
    cursor = None
    while True:
        node = graphql(query, cursor=cursor, **variables)
        for key in path:
            node = (node or {}).get(key)
        if not node:
            return
        yield from node["nodes"]
        if not node["pageInfo"]["hasNextPage"]:
            return
        cursor = node["pageInfo"]["endCursor"]


REPOS_QUERY = """
query($cursor: String, $author: CommitAuthor!, $emails: CommitAuthor!) {
  viewer {
    repositories(first: 40, after: $cursor,
                 affiliations: [OWNER, COLLABORATOR, ORGANIZATION_MEMBER],
                 ownerAffiliations: [OWNER, COLLABORATOR, ORGANIZATION_MEMBER]) {
      pageInfo { hasNextPage endCursor }
      nodes {
        id
        owner { login __typename }
        languages(first: 20, orderBy: {field: SIZE, direction: DESC}) {
          edges { size node { name } }
        }
        defaultBranchRef { target { ... on Commit {
          mine: history(author: $author) { totalCount }
          other: history(author: $emails) { totalCount }
        } } }
      }
    }
  }
}
"""

COMMITS_QUERY = """
query($cursor: String, $repo: ID!, $author: CommitAuthor!) {
  node(id: $repo) { ... on Repository { defaultBranchRef { target { ... on Commit {
    history(first: 100, after: $cursor, author: $author) {
      pageInfo { hasNextPage endCursor }
      nodes { oid authoredDate additions deletions messageHeadline parents { totalCount } }
    }
  } } } } }
}
"""


def collect():
    viewer = graphql("{ viewer { id login } }")["viewer"]
    if viewer["login"] != LOGIN:
        sys.exit("The token does not belong to the expected account.")
    filters = {"mine": {"id": viewer["id"]}, "other": {"emails": EXTRA_EMAILS}}

    repos = list(paginate(REPOS_QUERY, ["viewer", "repositories"],
                          author=filters["mine"], emails=filters["other"]))
    # A stable order keeps the repository a duplicated commit is credited to stable.
    repos.sort(key=lambda r: r["id"])

    commits = {}
    active = []
    for repo in repos:
        target = (repo["defaultBranchRef"] or {}).get("target") or {}
        found = False
        for key, author in filters.items():
            if not target.get(key, {}).get("totalCount"):
                continue
            found = True
            path = ["node", "defaultBranchRef", "target", "history"]
            for c in paginate(COMMITS_QUERY, path, repo=repo["id"], author=author):
                # Copied or rewritten repositories repeat commits under new hashes.
                identity = (c["authoredDate"], c["additions"], c["deletions"], c["messageHeadline"])
                commits.setdefault(identity, {**c, "repo": repo["id"]})
        if found:
            active.append(repo)
    return active, list(commits.values())


def summarize(repos, commits):
    authored = [c for c in commits if c["parents"]["totalCount"] < 2]
    sized = [c for c in authored if c["additions"] + c["deletions"] <= BULK_LINES]
    dates = [
        datetime.fromisoformat(c["authoredDate"].replace("Z", "+00:00")).astimezone(LOCAL_TZ)
        for c in authored
    ]
    today = datetime.now(LOCAL_TZ)
    by_year = Counter(d.year for d in dates)
    by_month = Counter((d.year, d.month) for d in dates)

    months = []
    for back in range(11, -1, -1):
        year, month = divmod(today.year * 12 + today.month - 1 - back, 12)
        months.append([f"{year}-{month + 1:02d}", by_month[(year, month + 1)]])

    per_repo = Counter(c["repo"] for c in authored)
    weights = Counter()
    for repo in repos:
        edges = repo["languages"]["edges"]
        size = sum(e["size"] for e in edges)
        for e in edges:
            weights[e["node"]["name"]] += per_repo[repo["id"]] * e["size"] / size
    total_weight = sum(weights.values()) or 1
    ranked = weights.most_common()
    languages = [[n, round(100 * w / total_weight, 1)] for n, w in ranked[:TOP_LANGUAGES]]
    rest = sum(w for _, w in ranked[TOP_LANGUAGES:])
    if rest:
        languages.append(["Other", round(100 * rest / total_weight, 1)])

    owners = {r["owner"]["login"]: r["owner"]["__typename"] for r in repos}
    first_year = min(by_year, default=today.year)
    return {
        "commits": len(authored),
        "merge_commits": len(commits) - len(authored),
        "repositories": len(repos),
        "organizations": sum(kind == "Organization" for kind in owners.values()),
        "lines_added": sum(c["additions"] for c in sized),
        "lines_removed": sum(c["deletions"] for c in sized),
        "bulk_commits_excluded": len(authored) - len(sized),
        "years": [[str(y), by_year[y]] for y in range(first_year, today.year + 1)],
        "months": months,
        "languages": languages,
    }


THEMES = {
    "light": {"surface": "#ffffff", "ink": "#191919", "muted": "#666666",
              "grid": "#e7e7e7", "axis": "#c2c2c2", "bar": "#257de0"},
    "dark": {"surface": "#191919", "ink": "#efefef", "muted": "#9c9c9c",
             "grid": "#303030", "axis": "#474747", "bar": "#338ced"},
}


def compact(number):
    if number >= 1_000_000:
        return f"{number / 1_000_000:.1f}M"
    if number >= 10_000:
        return f"{number / 1_000:.0f}K"
    return f"{number:,}"


def render(stats, theme, updated):
    c = THEMES[theme]
    out = []

    def text(x, y, value, size=12, color="muted", anchor="start", weight=400):
        out.append(f'<text x="{x:.1f}" y="{y:.1f}" font-size="{size}" fill="{c[color]}" '
                   f'text-anchor="{anchor}" font-weight="{weight}">{escape(str(value))}</text>')

    def columns(x, width, base, height, data, labels):
        peak = max((v for _, v in data), default=0) or 1
        slot = width / len(data)
        bar = min(36, slot - 8)
        for i, ((_, value), label) in enumerate(zip(data, labels)):
            centre = x + slot * (i + 0.5)
            h = height * value / peak
            if value:
                h = max(h, 2)
                r = min(4, h)
                out.append(
                    f'<path fill="{c["bar"]}" d="M{centre - bar / 2:.1f} {base}v{-(h - r):.1f}'
                    f'q0 {-r:.1f} {r:.1f} {-r:.1f}h{bar - 2 * r:.1f}q{r:.1f} 0 {r:.1f} {r:.1f}'
                    f'v{h - r:.1f}z"/>')
            text(centre, base - h - 6, compact(value), 11, "ink", "middle")
            text(centre, base + 16, label, 11, anchor="middle")
        out.append(f'<path stroke="{c["axis"]}" d="M{x} {base + 0.5}h{width}"/>')

    tiles = [
        (f'{stats["commits"]:,}', "Commits (excl. merges)"),
        (f'{stats["repositories"]:,}', "Repositories"),
        (f'{stats["organizations"]:,}', "Organizations"),
        (f'+{compact(stats["lines_added"])} / −{compact(stats["lines_removed"])}', "Lines changed*"),
    ]
    for i, (value, label) in enumerate(tiles):
        x = 24 + i * 194
        text(x, 52, value, 26, "ink", weight=600)
        text(x, 74, label)
    out.append(f'<path stroke="{c["grid"]}" d="M24 96.5h802"/>')

    text(24, 124, "Commits by year", 14, "ink", weight=600)
    columns(24, 240, 260, 96, stats["years"], [y for y, _ in stats["years"]])
    text(306, 124, "Last 12 months", 14, "ink", weight=600)
    names = [datetime.strptime(m, "%Y-%m").strftime("%b") for m, _ in stats["months"]]
    columns(306, 520, 260, 96, stats["months"], names)
    out.append(f'<path stroke="{c["grid"]}" d="M24 296.5h802"/>')

    text(24, 324, "Languages in the repositories I commit to (estimate)", 14, "ink", weight=600)
    peak = max((s for _, s in stats["languages"]), default=0) or 1
    y = 350
    for name, share in stats["languages"]:
        width = max(2, 560 * share / peak)
        r = min(4, width)
        text(24, y + 4, name)
        out.append(f'<path fill="{c["bar"]}" d="M170 {y - 5}h{width - r:.1f}q{r:.1f} 0 {r:.1f} {r:.1f}'
                   f'v{10 - 2 * r:.1f}q0 {r:.1f} {-r:.1f} {r:.1f}h{-(width - r):.1f}z"/>')
        text(170 + width + 8, y + 4, f"{share:.1f}%", 11, "ink")
        y += 24

    text(24, y + 22, f"Default branches, public and private. *Excludes {stats['bulk_commits_excluded']} "
                     f"commits over {BULK_LINES:,} lines. Updated {updated}.", 11)
    height = y + 42
    label = (f'{stats["commits"]:,} commits across {stats["repositories"]} repositories and '
             f'{stats["organizations"]} organizations')
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="850" height="{height}" '
            f'viewBox="0 0 850 {height}" role="img" aria-label="{label}" '
            'font-family="system-ui, -apple-system, Segoe UI, sans-serif">'
            f'<rect x="0.5" y="0.5" width="849" height="{height - 1}" rx="8" fill="{c["surface"]}" '
            f'stroke="{c["grid"]}"/>' + "".join(out) + "</svg>\n")


def table(stats):
    rows = [
        ("Commits (excluding merges)", f'{stats["commits"]:,}'),
        ("Merge commits", f'{stats["merge_commits"]:,}'),
        ("Repositories", stats["repositories"]),
        ("Organizations", stats["organizations"]),
        ("Lines added / removed", f'{stats["lines_added"]:,} / {stats["lines_removed"]:,}'),
        *[(f"Commits in {year}", f"{count:,}") for year, count in stats["years"]],
    ]
    return "\n".join(["| Metric | Value |", "|---|---:|", *[f"| {k} | {v} |" for k, v in rows]])


def main():
    stats = summarize(*collect())
    data_file = ASSETS / "stats.json"
    previous = json.loads(data_file.read_text()) if data_file.exists() else None

    # An expired or under-scoped token sees fewer repositories without raising an error.
    if previous and "--force" not in sys.argv:
        for key in ("commits", "repositories"):
            if stats[key] < previous[key] * 0.9:
                sys.exit(f"'{key}' fell from {previous[key]} to {stats[key]}. Check the token's "
                         "access, or run with --force if the drop is expected.")
    if not stats["commits"]:
        sys.exit("No commits found. Check the token's access.")
    if previous == stats:
        print("No change.")
        return

    ASSETS.mkdir(exist_ok=True)
    updated = datetime.now(LOCAL_TZ).strftime("%Y-%m-%d")
    for theme in THEMES:
        (ASSETS / f"stats-{theme}.svg").write_text(render(stats, theme, updated))
    readme = ROOT / "README.md"
    start, end = "<!--STATS:START-->", "<!--STATS:END-->"
    content = readme.read_text()
    head, found_start, tail = content.partition(start)
    _, found_end, tail = tail.partition(end)
    if not (found_start and found_end):
        sys.exit("README.md is missing the STATS markers.")
    readme.write_text(f"{head}{start}\n{table(stats)}\n{end}{tail}")
    data_file.write_text(json.dumps(stats, indent=2) + "\n")
    print(json.dumps(stats, indent=2))


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        # A traceback or message could expose private data in the public log.
        sys.exit(f"Failed with {type(error).__name__}. Details are withheld from the log.")
