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
          edges { size node { name color } }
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


def count_pull_requests():
    query = "query($q: String!) { search(query: $q, type: ISSUE) { issueCount } }"
    return graphql(query, q=f"author:{LOGIN} is:pr")["search"]["issueCount"]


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
    colors = {"Other": "#8f8bb0"}
    for repo in repos:
        edges = repo["languages"]["edges"]
        size = sum(e["size"] for e in edges)
        for e in edges:
            weights[e["node"]["name"]] += per_repo[repo["id"]] * e["size"] / size
            colors[e["node"]["name"]] = e["node"]["color"] or "#8f8bb0"
    # GitHub's Ruby red is too dark to read on the card background.
    if "Ruby" in colors:
        colors["Ruby"] = "#e0433c"
    total_weight = sum(weights.values()) or 1
    ranked = weights.most_common()
    languages = [[n, round(100 * w / total_weight, 1)] for n, w in ranked[:TOP_LANGUAGES]]
    rest = sum(w for _, w in ranked[TOP_LANGUAGES:])
    if rest:
        languages.append(["Other", round(100 * rest / total_weight, 1)])

    languages = [[name, share, colors[name]] for name, share in languages]
    days = sorted({d.date() for d in dates})
    runs = []
    for day in days:
        if runs and day - runs[-1][1] == timedelta(days=1):
            runs[-1][1] = day
        else:
            runs.append([day, day])

    def streak(run):
        if not run:
            return {"length": 0, "start": None, "end": None}
        start, end = run
        return {"length": (end - start).days + 1, "start": start.isoformat(), "end": end.isoformat()}

    # A streak stays current until a whole day passes without a commit.
    latest = runs[-1] if runs and (today.date() - runs[-1][1]).days <= 1 else None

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
        "active_days": len(days),
        "first_commit": days[0].isoformat() if days else None,
        "current_streak": streak(latest),
        "longest_streak": streak(max(runs, key=lambda r: r[1] - r[0], default=None)),
        "languages": languages,
    }


BG, BORDER, PINK, CYAN, YELLOW, PURPLE, MUTED = (
    "#141321", "#2f2b4a", "#fe428e", "#a9fef7", "#f8d847", "#8b5cf6", "#8f8bb0")
FONT = "font-family=\"'Segoe UI', Ubuntu, system-ui, sans-serif\""


def compact(number):
    if number >= 1_000_000:
        return f"{number / 1_000_000:.1f}M"
    if number >= 10_000:
        return f"{number / 1_000:.0f}K"
    return f"{number:,}"


def text(x, y, value, size=12, fill=CYAN, anchor="start", weight=400, extra=""):
    return (f'<text x="{x:.1f}" y="{y:.1f}" font-size="{size}" fill="{fill}" '
            f'text-anchor="{anchor}" font-weight="{weight}" {extra}>{escape(str(value))}</text>')


def panel(x, y, width, height):
    return (f'<rect x="{x + 0.5}" y="{y + 0.5}" width="{width - 1}" height="{height - 1}" '
            f'rx="10" fill="{BG}" stroke="{BORDER}"/>')


def svg(height, label, body, style=""):
    motion = ("@media (prefers-reduced-motion: reduce){*{animation:none!important}}" if style else "")
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="850" height="{height}" '
            f'viewBox="0 0 850 {height}" role="img" aria-label="{escape(label)}" {FONT}>'
            + (f"<style>{style}{motion}</style>" if style else "") + body + "</svg>\n")


def short_date(value):
    return datetime.fromisoformat(value).strftime("%b %d, %Y") if value else "-"


def overview_card(stats):
    year, in_year = stats["years"][-1]
    rows = [
        ("Total commits", f'{stats["commits"]:,}'),
        ("Pull requests", f'{stats["pull_requests"]:,}'),
        ("Repositories", f'{stats["repositories"]:,}'),
        ("Organizations", f'{stats["organizations"]:,}'),
        ("Lines added", f'+{compact(stats["lines_added"])}'),
        ("Lines removed", f'−{compact(stats["lines_removed"])}'),
    ]
    out = [panel(0, 0, 500, 220), text(24, 36, "GitHub Stats", 18, PINK, weight=700)]
    for i, (name, value) in enumerate(rows):
        y = 70 + i * 26
        out.append(f'<g class="row" style="animation-delay:{i * 0.12:.2f}s">'
                   f'<path d="M30 {y - 10}l5 5l-5 5l-5 -5z" fill="{YELLOW}"/>'
                   + text(46, y, f"{name}:", 14, weight=600) + text(220, y, value, 14, weight=700)
                   + "</g>")
    out.append(f'<circle cx="400" cy="118" r="58" fill="none" stroke="{BORDER}" stroke-width="9"/>'
               f'<circle class="ring" cx="400" cy="118" r="58" fill="none" stroke="{PINK}" '
               'stroke-width="9" stroke-linecap="round" transform="rotate(-90 400 118)"/>'
               + text(400, 122, f"{in_year:,}", 28, CYAN, "middle", 700)
               + text(400, 143, f"commits {year}", 11, MUTED, "middle"))

    out.append(panel(515, 0, 335, 220))
    out.append(text(539, 36, "Most Used Languages", 18, PINK, weight=700))
    out.append('<clipPath id="bar"><rect x="539" y="56" width="287" height="10" rx="5"/></clipPath>')
    x = 539.0
    total = sum(share for _, share, _ in stats["languages"]) or 1
    for _, share, color in stats["languages"]:
        width = 287 * share / total
        out.append(f'<rect clip-path="url(#bar)" x="{x:.1f}" y="56" width="{max(width - 2, 1):.1f}" '
                   f'height="10" fill="{color}"/>')
        x += width
    for i, (name, share, color) in enumerate(stats["languages"]):
        column, line = divmod(i, 4)
        lx, ly = 539 + column * 150, 96 + line * 27
        out.append(f'<circle cx="{lx + 5}" cy="{ly - 4}" r="5" fill="{color}"/>'
                   + text(lx + 17, ly, f"{name} {share:.1f}%", 12))
    out.append(text(539, 205, "Estimated from repository language mix", 10, MUTED))
    style = (".row{animation:in .6s ease backwards}@keyframes in{from{opacity:0;transform:translateX(-12px)}}"
             ".ring{stroke-dasharray:365;animation:draw 1.4s ease-out backwards}"
             "@keyframes draw{from{stroke-dashoffset:365}}")
    label = f'{stats["commits"]:,} commits and {stats["pull_requests"]:,} pull requests'
    return svg(220, label, "".join(out), style)


def streak_card(stats):
    current, longest = stats["current_streak"], stats["longest_streak"]

    def span(streak):
        if not streak["length"]:
            return "No active streak"
        return f'{short_date(streak["start"])} - {short_date(streak["end"])}'

    out = [panel(0, 0, 850, 180),
           f'<path stroke="{BORDER}" d="M283.5 30v120M566.5 30v120"/>',
           text(142, 78, f'{stats["active_days"]:,}', 34, PINK, "middle", 700),
           text(142, 110, "Days with commits", 14, PINK, "middle"),
           text(142, 134, f'Since {short_date(stats["first_commit"])}', 11, CYAN, "middle"),
           f'<circle cx="425" cy="70" r="40" fill="none" stroke="{PINK}" stroke-width="5"/>',
           f'<circle cx="425" cy="30" r="13" fill="{BG}"/>',
           f'<path class="flame" fill="{YELLOW}" d="M425 16c2 7 10 10 10 19a10 10 0 0 1-20 0'
           'c0-5 3-8 5-10c0 4 2 6 4 6c2-5-1-9 1-15z"/>',
           text(425, 82, current["length"], 32, YELLOW, "middle", 700),
           text(425, 137, "Current Streak (days)", 14, YELLOW, "middle", 700),
           text(425, 158, span(current), 11, CYAN, "middle"),
           text(708, 78, longest["length"], 34, PINK, "middle", 700),
           text(708, 110, "Longest Streak (days)", 14, PINK, "middle"),
           text(708, 134, span(longest), 11, CYAN, "middle")]
    style = (".flame{animation:pulse 1.6s ease-in-out infinite}"
             "@keyframes pulse{50%{opacity:.55}}")
    label = f'Longest commit streak: {longest["length"]} days'
    return svg(180, label, "".join(out), style)


def activity_card(stats):
    months = stats["months"]
    peak = max(v for _, v in months) or 1
    left, right, base, height = 40, 810, 232, 120
    points = [(left + (right - left) * i / (len(months) - 1), base - height * v / peak)
              for i, (_, v) in enumerate(months)]
    line = f"M{points[0][0]:.1f} {points[0][1]:.1f}"
    for (x0, y0), (x1, y1) in zip(points, points[1:]):
        # Horizontal control points keep the curve from overshooting the data.
        middle = (x0 + x1) / 2
        line += f"C{middle:.1f} {y0:.1f} {middle:.1f} {y1:.1f} {x1:.1f} {y1:.1f}"
    out = [panel(0, 0, 850, 270),
           f'<linearGradient id="fill" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="{PINK}" '
           f'stop-opacity=".55"/><stop offset="1" stop-color="{PINK}" stop-opacity="0"/></linearGradient>',
           text(24, 36, "Contribution Activity · last 12 months", 18, PINK, weight=700)]
    years = "     ".join(f"{year}: {count:,}" for year, count in stats["years"])
    out.append(text(24, 62, years, 13, YELLOW, weight=600, extra='xml:space="preserve"'))
    for step in range(4):
        out.append(f'<path stroke="{BORDER}" d="M{left} {base - height * step / 3:.1f}H{right}"/>')
    out.append(f'<path fill="url(#fill)" d="{line}L{right} {base}L{left} {base}z"/>')
    out.append(f'<path class="line" fill="none" stroke="{PINK}" stroke-width="2.5" d="{line}"/>')
    for (x, y), (month, value) in zip(points, months):
        out.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="4" fill="{CYAN}" stroke="{BG}" stroke-width="2"/>')
        out.append(text(x, y - 11, value, 11, CYAN, "middle", 600))
        out.append(text(x, base + 22, datetime.strptime(month, "%Y-%m").strftime("%b"), 11, MUTED, "middle"))
    style = (".line{stroke-dasharray:2000;animation:draw 2.2s ease-out backwards}"
             "@keyframes draw{from{stroke-dashoffset:2000}}")
    label = "Commits per month: " + ", ".join(f"{m} {v}" for m, v in months)
    return svg(270, label, "".join(out), style)


def wave(y, amplitude, color, opacity, name, bottom):
    # Two identical periods let a one-period slide loop without a seam.
    path = f"M0 {y}" + f"q212.5 {-amplitude} 425 0t425 0" * 2 + f"V{bottom}H0z"
    return f'<path class="{name}" fill="{color}" fill-opacity="{opacity}" d="{path}"/>'


WAVES = (".w1{animation:slide 14s linear infinite}.w2{animation:slide 9s linear infinite}"
         "@keyframes slide{to{transform:translateX(-850px)}}")
GRADIENT = ('<linearGradient id="sky" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#1b0b3b"/>'
            '<stop offset=".55" stop-color="#5b1a77"/><stop offset="1" stop-color="#c2266f"/></linearGradient>')


def header_banner():
    out = [GRADIENT, '<clipPath id="frame"><rect width="850" height="260" rx="14"/></clipPath>',
           '<g clip-path="url(#frame)"><rect width="850" height="260" fill="url(#sky)"/>']
    for i in range(46):
        x, y = (i * 197 + 31) % 850, (i * 83 + 17) % 170
        if 215 < x < 640 and 45 < y < 180:
            continue
        out.append(f'<circle class="star" style="animation-delay:{(i % 9) * 0.35:.2f}s" cx="{x}" cy="{y}" '
                   f'r="{1 + (i % 3) * 0.5}" fill="#fff"/>')
    out.append('<circle cx="728" cy="76" r="38" fill="#ffb86c" fill-opacity=".92"/>'
               '<circle cx="728" cy="76" r="54" fill="#ffb86c" fill-opacity=".18"/>')
    out.append(text(425, 96, "Nguyen Van Chien", 46, "#ffffff", "middle", 800))
    roles = ["Ruby on Rails & Python Developer", "Backend · APIs · AI Integration",
             "Born from farmer roots"]
    for i, role in enumerate(roles):
        out.append(text(425, 142, role, 21, CYAN, "middle", 600,
                        f'class="role r{i}" opacity="{1 if i == 0 else 0}"'))
    out.append(wave(204, 34, PINK, 0.35, "w1", 260))
    out.append(wave(220, -30, PURPLE, 0.55, "w2", 260))
    out.append(wave(238, 22, "#141321", 1, "w1", 260))
    out.append("</g>")
    style = WAVES + (
        ".star{animation:blink 3s ease-in-out infinite}@keyframes blink{50%{opacity:.2}}"
        ".role{animation:show 9s infinite}.r1{animation-delay:3s}.r2{animation-delay:6s}"
        "@keyframes show{0%{opacity:0}4%,30%{opacity:1}34%,100%{opacity:0}}")
    return svg(260, "Nguyen Van Chien, Ruby on Rails and Python developer", "".join(out), style)


def footer_banner():
    body = (GRADIENT + '<clipPath id="frame"><rect width="850" height="110" rx="14"/></clipPath>'
            '<g clip-path="url(#frame)">' + wave(40, 36, "url(#sky)", 1, "w1", 110)
            + wave(58, -30, PURPLE, 0.45, "w2", 110)
            + text(425, 92, "Thanks for visiting. Have a great day!", 15, "#ffffff", "middle", 600)
            + "</g>")
    return svg(110, "Thanks for visiting", body, WAVES)


def build_images(stats):
    return {
        "header.svg": header_banner(),
        "overview.svg": overview_card(stats),
        "streak.svg": streak_card(stats),
        "activity.svg": activity_card(stats),
        "footer.svg": footer_banner(),
    }


def table(stats):
    rows = [
        ("Commits (excluding merges)", f'{stats["commits"]:,}'),
        ("Merge commits", f'{stats["merge_commits"]:,}'),
        ("Pull requests", f'{stats["pull_requests"]:,}'),
        ("Days with commits", f'{stats["active_days"]:,}'),
        ("Current / longest streak (days)",
         f'{stats["current_streak"]["length"]} / {stats["longest_streak"]["length"]}'),
        ("Repositories", stats["repositories"]),
        ("Organizations", stats["organizations"]),
        ("Lines added / removed", f'{stats["lines_added"]:,} / {stats["lines_removed"]:,}'),
        *[(f"Commits in {year}", f"{count:,}") for year, count in stats["years"]],
    ]
    return "\n".join(["| Metric | Value |", "|---|---:|", *[f"| {k} | {v} |" for k, v in rows]])


def main():
    stats = summarize(*collect())
    stats["pull_requests"] = count_pull_requests()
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
    # The date moves only with the data, so an unchanged run produces no commit.
    unchanged = previous and {k: v for k, v in previous.items() if k != "updated"} == stats
    stats["updated"] = previous["updated"] if unchanged else datetime.now(LOCAL_TZ).date().isoformat()

    readme = ROOT / "README.md"
    start, end = "<!--STATS:START-->", "<!--STATS:END-->"
    head, found_start, tail = readme.read_text().partition(start)
    _, found_end, tail = tail.partition(end)
    if not (found_start and found_end):
        sys.exit("README.md is missing the STATS markers.")

    ASSETS.mkdir(exist_ok=True)
    outputs = {ASSETS / name: content for name, content in build_images(stats).items()}
    outputs[readme] = f"{head}{start}\n{table(stats)}\n{end}{tail}"
    outputs[data_file] = json.dumps(stats, indent=2) + "\n"
    changed = 0
    for path, content in outputs.items():
        if not path.exists() or path.read_text() != content:
            path.write_text(content)
            changed += 1
    print(json.dumps(stats, indent=2) if changed else "No change.")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        # A traceback or message could expose private data in the public log.
        sys.exit(f"Failed with {type(error).__name__}. Details are withheld from the log.")
