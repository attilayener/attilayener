#!/usr/bin/env python3
"""Keeps the profile README's open-source section up to date.

What it does (standard library only, no pip install needed):
  1. Finds every pull request / issue you opened in repositories you do NOT own.
  2. Rewrites the stats line and the project table between the markers in README.md (optional sections are skipped if their markers are missing).
  3. Draws a minimal x-y line chart (last 12 months) as two SVG files (light + dark), only when the README references the chart assets.

Run by .github/workflows/update-profile.yml, but it also works locally:
  GITHUB_TOKEN=... GH_USER=attilayener python scripts/update_profile.py
"""
import json
import math
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from html import escape
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
README = ROOT / "README.md"
ASSETS = ROOT / "assets"

USER = os.environ.get("GH_USER", "attilayener")
TOKEN = os.environ.get("GITHUB_TOKEN", "")
MAX_PROJECTS = 8
MONTHS = 12
MONTH_NAMES = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
               "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


# --------------------------------------------------------------------------
# GitHub API
# --------------------------------------------------------------------------
def api(path):
    """GET a GitHub REST endpoint and return parsed JSON. Fails loudly on errors."""
    url = path if path.startswith("http") else "https://api.github.com" + path
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "profile-readme-updater",
    }
    if TOKEN:
        headers["Authorization"] = "Bearer " + TOKEN
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as err:
        sys.exit(f"GitHub API error {err.code} for {url}: {err.read()[:200]!r}")


def search_issues(kind):
    """All items of `kind` ('pr' or 'issue') authored by USER in repos not owned by USER."""
    query = f"author:{USER} type:{kind} -user:{USER}"
    items, page = [], 1
    while page <= 10:  # the search API serves at most 1000 results
        data = api("/search/issues?" + urllib.parse.urlencode(
            {"q": query, "per_page": 100, "page": page, "sort": "created", "order": "desc"}))
        items.extend(data.get("items", []))
        if len(data.get("items", [])) < 100 or len(items) >= data.get("total_count", 0):
            break
        page += 1
    return items


def parse_date(value):
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def pr_state(item):
    if (item.get("pull_request") or {}).get("merged_at"):
        return "merged"
    return "open" if item["state"] == "open" else "closed"


# --------------------------------------------------------------------------
# Data shaping
# --------------------------------------------------------------------------
def group_by_repo(prs):
    repos = {}
    for pr in prs:
        full_name = pr["repository_url"].split("/repos/")[1]
        entry = repos.setdefault(full_name, {"merged": 0, "open": 0, "closed": 0})
        entry[pr_state(pr)] += 1
    return repos


def month_buckets(now):
    """The last MONTHS calendar months as (year, month) tuples, oldest first."""
    year, month = now.year, now.month
    out = []
    for _ in range(MONTHS):
        out.append((year, month))
        month -= 1
        if month == 0:
            year, month = year - 1, 12
    return out[::-1]


def monthly_counts(items, now):
    buckets = month_buckets(now)
    counts = {b: 0 for b in buckets}
    for item in items:
        d = parse_date(item["created_at"])
        key = (d.year, d.month)
        if key in counts:
            counts[key] += 1
    return buckets, [counts[b] for b in buckets]


# --------------------------------------------------------------------------
# Markdown blocks
# --------------------------------------------------------------------------
def clean(text, limit=70):
    text = " ".join((text or "").split()).replace("|", "/")
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return escape(text, quote=False)


def stats_block(prs, issues, repos):
    merged = sum(1 for p in prs if pr_state(p) == "merged")
    opened = sum(1 for p in prs if pr_state(p) == "open")
    return (
        '<p align="center">'
        f"<b>{merged}</b> merged PRs &nbsp;·&nbsp; "
        f"<b>{opened}</b> open PRs &nbsp;·&nbsp; "
        f"<b>{len(repos)}</b> projects &nbsp;·&nbsp; "
        f"<b>{len(issues)}</b> issues opened"
        "</p>"
    )


def projects_block(repos):
    if not repos:
        return ("_No public pull requests to other projects found yet. "
                "This table fills in automatically as soon as they appear._")
    ranked = sorted(repos.items(), key=lambda kv: (-kv[1]["merged"], -kv[1]["open"], kv[0]))
    rows = ["| Project | Merged | Open | About |", "|:--|:-:|:-:|:--|"]
    for full_name, counts in ranked[:MAX_PROJECTS]:
        info = api(f"/repos/{full_name}")
        link = f"https://github.com/{full_name}/pulls?q=is%3Apr+author%3A{USER}"
        rows.append(
            f"| [{full_name}]({link}) | {counts['merged']} | {counts['open']} "
            f"| {clean(info.get('description'))} |"
        )
    if len(ranked) > MAX_PROJECTS:
        rows.append(f"| _…and {len(ranked) - MAX_PROJECTS} more_ | | | |")
    return "\n".join(rows)


def replace_between(text, tag, content):
    start, end = f"<!--{tag}:START-->", f"<!--{tag}:END-->"
    pattern = re.compile(re.escape(start) + r".*?" + re.escape(end), re.DOTALL)
    if not pattern.search(text):
        # Optional sections (e.g. STATS after a README redesign) are skipped, not fatal.
        print(f"warning: marker {start} ... {end} not found, skipping", file=sys.stderr)
        return text
    return pattern.sub(lambda _m: f"{start}\n{content}\n{end}", text)


# --------------------------------------------------------------------------
# SVG chart
# --------------------------------------------------------------------------
THEMES = {
    "light": dict(text="#1f2328", muted="#656d76", grid="#d8dee4", axis="#8c959f", accent="#0969da"),
    "dark": dict(text="#e6edf3", muted="#8b949e", grid="#30363d", axis="#6e7681", accent="#58a6ff"),
}


def nice_top(vmax):
    vmax = max(4, vmax)
    for step in (1, 2, 5, 10, 20, 50, 100, 200, 500, 1000):
        if vmax / step <= 5:
            return step, math.ceil(vmax / step) * step
    return 1000, math.ceil(vmax / 1000) * 1000


def build_svg(buckets, values, theme):
    c = THEMES[theme]
    W, H = 760, 280
    L, R, T, B = 48, 24, 62, 44
    pw, ph = W - L - R, H - T - B
    step, top = nice_top(max(values))
    n = len(values)

    def x(i):
        return L + i * pw / (n - 1)

    def y(v):
        return T + ph - (v / top) * ph

    total = sum(values)
    font = "-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif"
    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" width="{W}" height="{H}" '
        f'role="img" aria-label="Open-source contributions per month, last {MONTHS} months">',
        f'<g font-family="{font}">',
        f'<text x="{L}" y="26" font-size="15" font-weight="600" fill="{c["text"]}">'
        "Open-source contributions</text>",
        f'<text x="{L}" y="46" font-size="12" fill="{c["muted"]}">'
        f"Pull requests and issues opened in other projects · last {MONTHS} months · {total} total</text>",
    ]
    # horizontal grid + y labels
    for tick in range(0, top + 1, step):
        ty = y(tick)
        out.append(f'<line x1="{L}" y1="{ty:.1f}" x2="{W - R}" y2="{ty:.1f}" '
                   f'stroke="{c["grid"]}" stroke-width="1"/>')
        out.append(f'<text x="{L - 10}" y="{ty + 4:.1f}" font-size="11" text-anchor="end" '
                   f'fill="{c["muted"]}">{tick}</text>')
    # axes
    out.append(f'<line x1="{L}" y1="{T}" x2="{L}" y2="{T + ph}" stroke="{c["axis"]}" stroke-width="1.2"/>')
    out.append(f'<line x1="{L}" y1="{T + ph}" x2="{W - R}" y2="{T + ph}" stroke="{c["axis"]}" stroke-width="1.2"/>')
    # area + line
    points = [(x(i), y(v)) for i, v in enumerate(values)]
    base = T + ph
    area = f"M{points[0][0]:.1f},{base} " + " ".join(f"L{px:.1f},{py:.1f}" for px, py in points) \
        + f" L{points[-1][0]:.1f},{base} Z"
    line = " ".join(f"{px:.1f},{py:.1f}" for px, py in points)
    out.append(f'<path d="{area}" fill="{c["accent"]}" fill-opacity="0.10"/>')
    out.append(f'<polyline points="{line}" fill="none" stroke="{c["accent"]}" stroke-width="2.5" '
               'stroke-linejoin="round" stroke-linecap="round"/>')
    # points, value labels, x labels
    for i, ((px, py), v) in enumerate(zip(points, values)):
        out.append(f'<circle cx="{px:.1f}" cy="{py:.1f}" r="3.5" fill="{c["accent"]}"/>')
        if v:
            out.append(f'<text x="{px:.1f}" y="{py - 10:.1f}" font-size="11" font-weight="600" '
                       f'text-anchor="middle" fill="{c["text"]}">{v}</text>')
        year, month = buckets[i]
        label = MONTH_NAMES[month - 1]
        if i == 0 or month == 1:
            label += f" '{year % 100:02d}"
        out.append(f'<text x="{px:.1f}" y="{T + ph + 22}" font-size="11" text-anchor="middle" '
                   f'fill="{c["muted"]}">{label}</text>')
    out.append("</g></svg>")
    return "\n".join(out) + "\n"


# --------------------------------------------------------------------------
def main():
    now = datetime.now(timezone.utc)
    prs = search_issues("pr")
    issues = search_issues("issue")
    repos = group_by_repo(prs)

    text = README.read_text(encoding="utf-8")
    text = replace_between(text, "STATS", stats_block(prs, issues, repos))
    text = replace_between(text, "PROJECTS", projects_block(repos))
    README.write_text(text, encoding="utf-8")

    monthly_values = None
    # Only render the chart if the README references it; avoids committing unused assets.
    if "assets/oss-activity-light.svg" in text:
        buckets, monthly_values = monthly_counts(prs + issues, now)
        ASSETS.mkdir(exist_ok=True)
        for theme in THEMES:
            (ASSETS / f"oss-activity-{theme}.svg").write_text(build_svg(buckets, monthly_values, theme), encoding="utf-8")

    print(f"{len(prs)} PRs, {len(issues)} issues, {len(repos)} projects, monthly = {monthly_values}")


if __name__ == "__main__":
    main()
