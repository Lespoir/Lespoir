"""Generate a PR-only activity chart split by type. Store aggregate counts only, never PR metadata."""
import argparse
from calendar import monthrange
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from html import escape
import json
from math import ceil
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time as clock
from zoneinfo import ZoneInfo

BOGOTA = ZoneInfo('America/Bogota')
ROOT = Path(__file__).resolve().parents[1]
PROFILE_START = date(2026, 8, 1)
CATEGORY_LIVE_START = date(2026, 12, 1)
RECHECK_RECENT_DAYS = 2

LIGHT_COLORS = ['#ebedf0', '#9be9a8', '#40c463', '#30a14e', '#216e39']
DARK_COLORS = ['#161b22', '#0e4429', '#006d32', '#26a641', '#39d353']

SERIES = [
    ('feature', 'Features'),
    ('enhancement', 'Enhancements'),
    ('bugfix', 'Bugfixes'),
]

CATEGORY_COLORS = {
    'light': {'feature': '#376fba', 'enhancement': '#7759b6', 'bugfix': '#cf5c36'},
    'dark': {'feature': '#79b8ff', 'enhancement': '#c4a7ff', 'bugfix': '#f79d7e'},
}

# Closed months (Aug–Nov 2026) were classified once with AI for ~661 unprefixed titles
# and frozen as aggregate monthly totals; Dec 2026 onward uses deterministic classification.
FROZEN_MONTHLY_CATEGORIES = {
    '2026-08': {'feature': 121, 'enhancement': 82, 'bugfix': 96},
    '2026-09': {'feature': 151, 'enhancement': 86, 'bugfix': 159},
    '2026-10': {'feature': 164, 'enhancement': 183, 'bugfix': 126},
    '2026-11': {'feature': 340, 'enhancement': 228, 'bugfix': 202},
}

CONVENTIONAL_PREFIX_MAP = {
    'feat': 'feature',
    'feature': 'feature',
    'fix': 'bugfix',
    'bugfix': 'bugfix',
    'hotfix': 'bugfix',
    'revert': 'bugfix',
    'refactor': 'enhancement',
    'perf': 'enhancement',
    'chore': 'enhancement',
    'docs': 'enhancement',
    'test': 'enhancement',
    'tests': 'enhancement',
    'ci': 'enhancement',
    'style': 'enhancement',
    'build': 'enhancement',
    'ops': 'enhancement',
}

PR_PAGE_QUERY = """
query($q: String!, $cursor: String) {
  viewer { login }
  search(query: $q, type: ISSUE, first: 100, after: $cursor) {
    issueCount
    pageInfo { hasNextPage endCursor }
    nodes {
      ... on PullRequest {
        title
        headRefName
        labels(first: 10) { nodes { name } }
      }
    }
  }
}
"""


def window(end):
    return [end - timedelta(days=i) for i in range(364, -1, -1)]


def validate_owner(owner):
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9-]{0,38}', owner):
        raise ValueError('Invalid GitHub username')


def search_for_range(owner, start_utc, end_utc):
    validate_owner(owner)
    stamp = lambda dt: dt.strftime('%Y-%m-%dT%H:%M:%SZ')
    return f'is:pr is:merged author:{owner} merged:{stamp(start_utc)}..{stamp(end_utc)}'


def day_utc_bounds(day):
    start = datetime.combine(day, time.min, BOGOTA).astimezone(timezone.utc)
    end = start + timedelta(days=1) - timedelta(seconds=1)
    return start, end


def search_for_day(owner, day):
    start, end = day_utc_bounds(day)
    return search_for_range(owner, start, end)


def graphql(query, variables=None):
    # gh uses an existing login locally and GH_TOKEN in Actions. Never extract a token.
    body = {'query': query}
    if variables is not None:
        body['variables'] = variables
    for attempt in range(3):
        result = subprocess.run(
            ['gh', 'api', 'graphql', '--input', '-'],
            input=json.dumps(body), text=True, capture_output=True,
            timeout=90,
        )
        if result.returncode == 0:
            payload = json.loads(result.stdout)
            if not payload.get('errors') and payload.get('data'):
                return payload['data']
        if attempt < 2:
            clock.sleep(3 * (attempt + 1))
    # Do not copy API responses into public Actions logs.
    raise RuntimeError('GitHub count lookup failed. Check token access and API limits. Existing charts were kept.')


def _call_request(request, query, variables=None):
    if variables is None:
        return request(query)
    return request(query, variables)


def fetch_counts(owner, days, request=graphql, pause=clock.sleep):
    counts = {}
    for offset in range(0, len(days), 14):
        batch = days[offset:offset + 14]
        fields = [f'd{i}: search(query: {json.dumps(search_for_day(owner, day))}, type: ISSUE, first: 1) {{ issueCount }}'
                  for i, day in enumerate(batch)]
        data = _call_request(request, 'query { viewer { login } ' + ' '.join(fields) + ' }')
        if data['viewer']['login'].lower() != owner.lower():
            raise RuntimeError('Use a token belonging to the profile owner, so private counts reflect their access.')
        for i, day in enumerate(batch):
            count = data.get(f'd{i}', {}).get('issueCount')
            if type(count) is not int or count < 0:
                raise RuntimeError('GitHub returned an incomplete count response. Existing charts were kept.')
            counts[day.isoformat()] = count
        if offset + len(batch) < len(days):
            pause(1)
    return counts


def classify_pr(title, branch='', labels=()):
    """Classify a merged PR into feature, enhancement, or bugfix using deterministic rules."""
    text = (title or '').strip()
    lower_title = text.lower()
    lower_branch = (branch or '').strip().lower()
    lower_labels = {str(label).strip().lower() for label in (labels or ())}

    match = re.match(r'^([a-zA-Z]+)(\([^)]*\))?!?:\s*', text)
    if match:
        prefix = match.group(1).lower()
        if prefix in CONVENTIONAL_PREFIX_MAP:
            return CONVENTIONAL_PREFIX_MAP[prefix]

    if 'bug' in lower_labels or 'hotfix' in lower_labels or lower_branch.startswith(('fix/', 'fix-', 'hotfix/', 'bugfix/')):
        return 'bugfix'
    if lower_branch.startswith(('feat/', 'feature/')):
        return 'feature'
    if lower_branch.startswith(('refactor/', 'perf/', 'chore/', 'docs/', 'ci/', 'test/', 'standards/', 'cost-opt/')):
        return 'enhancement'

    if re.search(r'\b(fix|fixes|fixed|bug|hotfix|revert|regression|crash|broken)\b', lower_title):
        return 'bugfix'
    if re.search(r'^(add|create|implement|introduce|build|new|enable|support|allow|launch|expose)\b', lower_title):
        return 'feature'
    return 'enhancement'


def _empty_bucket():
    return {'feature': 0, 'enhancement': 0, 'bugfix': 0}


def _valid_bucket(bucket):
    return (
        isinstance(bucket, dict)
        and set(bucket.keys()) == {'feature', 'enhancement', 'bugfix'}
        and all(type(bucket[k]) is int and bucket[k] >= 0 for k in ('feature', 'enhancement', 'bugfix'))
    )


def _fetch_range_categories(owner, start_utc, end_utc, request=graphql, pause=clock.sleep):
    query_str = search_for_range(owner, start_utc, end_utc)
    bucket = _empty_bucket()
    cursor = None
    fetched = 0
    while True:
        variables = {'q': query_str, 'cursor': cursor}
        data = _call_request(request, PR_PAGE_QUERY, variables)
        if data['viewer']['login'].lower() != owner.lower():
            raise RuntimeError('Use a token belonging to the profile owner, so private counts reflect their access.')
        search = data.get('search')
        if not isinstance(search, dict) or type(search.get('issueCount')) is not int:
            raise RuntimeError('GitHub returned an incomplete classification response. Existing charts were kept.')
        expected = search['issueCount']
        if cursor is None and expected > 950 and (end_utc - start_utc).total_seconds() >= 60:
            mid = start_utc + timedelta(seconds=int((end_utc - start_utc).total_seconds() // 2))
            left = _fetch_range_categories(owner, start_utc, mid, request, pause)
            right = _fetch_range_categories(owner, mid + timedelta(seconds=1), end_utc, request, pause)
            return {k: left[k] + right[k] for k in bucket}
        for node in search.get('nodes') or []:
            if not node:
                continue
            labels = [item['name'] for item in (node.get('labels') or {}).get('nodes') or [] if item and 'name' in item]
            category = classify_pr(node.get('title'), node.get('headRefName'), labels)
            bucket[category] += 1
            fetched += 1
        page_info = search.get('pageInfo') or {}
        if not page_info.get('hasNextPage'):
            break
        cursor = page_info.get('endCursor')
        if not cursor:
            break
        pause(0.25)
    if fetched != expected and expected <= 950:
        raise RuntimeError('GitHub returned an incomplete PR list for category counts. Existing charts were kept.')
    return bucket


def fetch_daily_categories(owner, counts, end_day, existing_daily=None, request=graphql, pause=clock.sleep):
    """Fetch aggregate category counts for days >= CATEGORY_LIVE_START, reusing verified closed days."""
    existing_daily = existing_daily or {}
    cutoff = end_day - timedelta(days=RECHECK_RECENT_DAYS)
    daily_categories = {}
    fetched_days = 0
    for day_str in sorted(counts):
        day = date.fromisoformat(day_str)
        if day < CATEGORY_LIVE_START:
            continue
        total = counts[day_str]
        if total == 0:
            daily_categories[day_str] = _empty_bucket()
            continue
        cached = existing_daily.get(day_str)
        if day < cutoff and _valid_bucket(cached) and sum(cached.values()) == total:
            daily_categories[day_str] = dict(cached)
            continue
        if fetched_days > 0:
            pause(0.25)
        start_utc, end_utc = day_utc_bounds(day)
        bucket = _fetch_range_categories(owner, start_utc, end_utc, request, pause)
        daily_categories[day_str] = bucket
        counts[day_str] = sum(bucket.values())
        fetched_days += 1
    return daily_categories


def build_monthly_categories(counts, daily_categories, frozen=None):
    """Aggregate monthly category buckets for all months on or after PROFILE_START."""
    frozen = FROZEN_MONTHLY_CATEGORIES if frozen is None else frozen
    filtered_days = sorted(date.fromisoformat(d) for d in counts if date.fromisoformat(d) >= PROFILE_START)
    if not filtered_days:
        raise ValueError('No daily counts are available for the profile display period.')
    start, end = filtered_days[0], filtered_days[-1]
    months_present = sorted({d.replace(day=1) for d in filtered_days})
    monthly = {}
    for month in months_present:
        ym = month.strftime('%Y-%m')
        last_day = month.replace(day=monthrange(month.year, month.month)[1])
        is_complete = month >= start and last_day <= end
        if ym in frozen and is_complete:
            monthly[ym] = dict(frozen[ym])
            continue
        bucket = _empty_bucket()
        for day in filtered_days:
            if day.year == month.year and day.month == month.month:
                day_str = day.isoformat()
                day_bucket = daily_categories.get(day_str)
                if _valid_bucket(day_bucket):
                    for key in bucket:
                        bucket[key] += day_bucket[key]
                elif counts.get(day_str, 0) > 0:
                    bucket['enhancement'] += counts[day_str]
        monthly[ym] = bucket
    return monthly


def shade(count):
    return 0 if count == 0 else 1 if count < 5 else 2 if count < 10 else 3 if count < 20 else 4


def readme_chart():
    return """<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/merged-prs-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="assets/merged-prs-light.svg">
  <img alt="Monthly merged pull requests by type from August 2026 onward." src="assets/merged-prs-light.svg" width="100%">
</picture>"""


def replace_readme_chart(readme, chart):
    start, end = '<!-- PR-CHART:START -->', '<!-- PR-CHART:END -->'
    if readme.count(start) != 1 or readme.count(end) != 1 or readme.index(start) > readme.index(end):
        raise ValueError('README must contain exactly one ordered PR-CHART marker pair.')
    return readme.split(start)[0] + start + '\n' + chart + '\n' + end + readme.split(end)[1]


def nice_ceiling(maximum):
    if maximum <= 0:
        return 10
    # Leave extra headroom for stacked count + percentage labels above the tallest bar.
    target = maximum * 1.24
    magnitude = 10 ** max(0, len(str(int(target))) - 1)
    step = magnitude / 2 if target / magnitude <= 2.5 else magnitude
    return max(2, int(ceil(target / step) * step))


def pct_labels(values):
    """Return integer percentage shares summing to 100% (largest-remainder), or zeros when empty."""
    total = sum(values)
    if total <= 0:
        return [0 for _ in values]
    exact = [100.0 * v / total for v in values]
    floors = [int(x) for x in exact]
    remainder = 100 - sum(floors)
    order = sorted(range(len(values)), key=lambda i: exact[i] - floors[i], reverse=True)
    for i in order[:remainder]:
        floors[i] += 1
    return floors


def render_daily_svg(counts, updated, dark=False):
    days = [date.fromisoformat(d) for d in counts]
    start, end = days[0], days[-1]
    anchor = start - timedelta(days=(start.weekday() + 1) % 7)
    ink, soft, border, bg = ('#f0f6fc', '#9198a1', '#3d444d', '#0d1117') if dark else ('#1f2328', '#59636e', '#d1d9e0', '#ffffff')
    colors = DARK_COLORS if dark else LIGHT_COLORS
    total = sum(counts.values())
    label = f'{total:,} merged pull requests in the last 365 days'
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="760" height="205" viewBox="0 0 760 205" role="img" aria-labelledby="title desc">',
             f'<title id="title">{label}</title>',
             f'<desc id="desc">PRs authored by Lespoir, counted on their merge date in America/Bogota. {start} through {end}, including today. Counts include accessible public and private repositories. Updated {escape(updated)}. Daily counts appear in each square title.</desc>',
             f'<rect x=".5" y=".5" width="759" height="204" rx="6" fill="{bg}" stroke="{border}"/>',
             f'<g font-family="-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif" fill="{soft}" font-size="10">',
             f'<text x="18" y="27" fill="{ink}" font-size="14" font-weight="600">{label}</text>']
    for day in days:
        column, row = divmod((day - anchor).days, 7)
        if day.day == 1:
            parts.append(f'<text x="{47 + column * 13}" y="53">{day.strftime("%b")}</text>')
        count = counts[day.isoformat()]
        parts.append(f'<rect x="{47 + column * 13}" y="{63 + row * 13}" width="10" height="10" rx="2" fill="{colors[shade(count)]}"><title>{day}: {count} merged PRs</title></rect>')
    for row, name in [(1, 'Mon'), (3, 'Wed'), (5, 'Fri')]:
        parts.append(f'<text x="17" y="{71 + row * 13}">{name}</text>')
    parts.append(f'<text x="18" y="171">{start.strftime("%b %d, %Y")} – {end.strftime("%b %d, %Y")}</text>')
    parts.append('<text x="630" y="171">Less</text>')
    for i, color in enumerate(colors):
        parts.append(f'<rect x="{657+i*12}" y="162" width="9" height="9" rx="2" fill="{color}"/>')
    parts.append('<text x="721" y="171">More</text>')
    parts.append(f'<text x="18" y="190">Updated {escape(updated)} · Bogotá time</text></g></svg>')
    return '\n'.join(parts) + '\n'


def render_svg(counts, updated, dark=False, monthly_categories=None):
    filtered = {day: count for day, count in counts.items() if date.fromisoformat(day) >= PROFILE_START}
    if not filtered:
        raise ValueError('No daily counts are available for the profile display period.')
    days = sorted(date.fromisoformat(day) for day in filtered)
    start, end = days[0], days[-1]
    months = sorted({day.replace(day=1) for day in days})

    rows = []
    for month in months:
        ym = month.strftime('%Y-%m')
        if monthly_categories and ym in monthly_categories:
            bucket = monthly_categories[ym]
        else:
            month_total = sum(filtered[d.isoformat()] for d in days if d.year == month.year and d.month == month.month)
            bucket = {'feature': 0, 'enhancement': month_total, 'bugfix': 0}
        rows.append({
            'month': month,
            'feature': bucket['feature'],
            'enhancement': bucket['enhancement'],
            'bugfix': bucket['bugfix'],
        })

    ink, soft, border, bg = (
        ('#f0f6fc', '#a5afbb', '#30363d', '#0d1117') if dark else
        ('#1f2328', '#59636e', '#d8dee4', '#ffffff')
    )
    colors = CATEGORY_COLORS['dark' if dark else 'light']

    maximum = max(max(row['feature'], row['enhancement'], row['bugfix']) for row in rows)
    ceiling = nice_ceiling(maximum)
    period = f'{start.strftime("%b %d, %Y")} – {end.strftime("%b %d, %Y")}'

    width, height = 760, 344
    plot_left, plot_right = 48, 734
    plot_top, plot_bottom = 102, 248
    plot_height = plot_bottom - plot_top

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}" role="img" aria-labelledby="title desc">',
        f'<title id="title">Monthly merged pull requests by type · {period}</title>',
        f'<desc id="desc">PRs authored by Lespoir, grouped by merge month in America/Bogota and split into Features, Enhancements, and Bugfixes with counts and monthly shares. {period}. Asterisks mark partial months within this window. Updated {escape(updated)}.</desc>',
        f'<rect x=".5" y=".5" width="{width - 1}" height="{height - 1}" rx="6" fill="{bg}" stroke="{border}"/>',
        f'<g font-family="-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif" font-size="11" fill="{soft}">',
        f'<text x="22" y="34" fill="{ink}" font-size="15" font-weight="600">Monthly PRs by type · {period}</text>',
    ]

    legend_x = 22
    legend_y = 58
    legend_widths = {'feature': 52, 'enhancement': 82, 'bugfix': 50}
    for key, label in SERIES:
        parts.append(f'<rect x="{legend_x}" y="{legend_y - 9}" width="10" height="10" rx="2" fill="{colors[key]}"/>')
        parts.append(f'<text x="{legend_x + 15}" y="{legend_y}" fill="{ink}" font-size="11" font-weight="500">{label}</text>')
        legend_x += 15 + legend_widths[key] + 18

    for value in (0, ceiling / 2, ceiling):
        y = plot_bottom - (value / ceiling) * plot_height
        parts.extend([
            f'<path d="M{plot_left} {y:g}H{plot_right}" stroke="{border}" fill="none"/>',
            f'<text x="{plot_left - 9}" y="{y + 4:g}" text-anchor="end">{value:,.0f}</text>',
        ])

    n_months = len(rows)
    step = (plot_right - plot_left) / n_months
    group_width = min(106, step * 0.74)
    bar_gap = max(2.0, min(5.0, group_width * 0.055))
    bar_width = (group_width - 2 * bar_gap) / 3
    value_font = 11 if n_months <= 6 else (9.5 if n_months <= 8 else 8.5)
    pct_font = 9.5 if n_months <= 6 else (8.5 if n_months <= 8 else 7.5)

    for index, row in enumerate(rows):
        month = row['month']
        last_day = month.replace(day=monthrange(month.year, month.month)[1])
        partial = month < start or last_day > end
        month_name = month.strftime('%b') + ('*' if partial else '')
        month_total = row['feature'] + row['enhancement'] + row['bugfix']
        shares = pct_labels([row['feature'], row['enhancement'], row['bugfix']])

        group_center = plot_left + (index + 0.5) * step
        group_left = group_center - group_width / 2

        for series_index, (key, label) in enumerate(SERIES):
            count = row[key]
            share = shares[series_index]
            x = group_left + series_index * (bar_width + bar_gap)
            bar_h = (count / ceiling) * plot_height if ceiling > 0 else 0
            y = plot_bottom - bar_h
            title = f'{month.strftime("%B %Y")} · {label}: {count:,} merged PRs ({share}%)'
            if partial:
                title += f' ({max(start, month):%b %d}–{min(end, last_day):%b %d}; partial month)'
            cx = x + bar_width / 2
            parts.append(
                f'<rect x="{x:.2f}" y="{y:.2f}" width="{bar_width:.2f}" height="{bar_h:.2f}" rx="3" '
                f'fill="{colors[key]}" data-month="{month:%Y-%m}" data-category="{key}" data-count="{count}" '
                f'data-pct="{share}" data-partial="{str(partial).lower()}"><title>{title}</title></rect>'
            )
            parts.append(
                f'<text x="{cx:.2f}" y="{y - 16:.2f}" text-anchor="middle" '
                f'fill="{ink}" stroke="{bg}" stroke-width="3" paint-order="stroke" stroke-linejoin="round" '
                f'font-size="{value_font:g}" font-weight="600">{count:,}</text>'
            )
            parts.append(
                f'<text x="{cx:.2f}" y="{y - 5:.2f}" text-anchor="middle" '
                f'fill="{soft}" stroke="{bg}" stroke-width="3" paint-order="stroke" stroke-linejoin="round" '
                f'font-size="{pct_font:g}" font-weight="500">{share}%</text>'
            )

        parts.append(f'<text x="{group_center:.2f}" y="268" text-anchor="middle" fill="{ink}" font-size="11.5" font-weight="600">{month_name}</text>')
        parts.append(f'<text x="{group_center:.2f}" y="283" text-anchor="middle" fill="{soft}" font-size="10">{month_total:,} total</text>')

    parts.extend([
        '<text x="22" y="310">* Partial month within the displayed period.</text>',
        f'<text x="22" y="328">Updated {escape(updated)} · Bogotá time</text>',
        '</g></svg>',
    ])
    return '\n'.join(parts) + '\n'


def _load_existing_daily_categories(output):
    snapshot_path = output / 'merged-prs.json'
    if not snapshot_path.exists():
        return {}
    try:
        payload = json.loads(snapshot_path.read_text())
    except (OSError, ValueError):
        return {}
    daily = payload.get('daily_categories')
    return daily if isinstance(daily, dict) else {}


def update(owner, output, end=None, request=graphql, pause=clock.sleep, readme_path=None):
    now = datetime.now(BOGOTA)
    end_day = end or now.date()
    days = window(end_day)
    counts = fetch_counts(owner, days, request, pause)
    existing_daily = _load_existing_daily_categories(output)
    daily_categories = fetch_daily_categories(owner, counts, end_day, existing_daily, request, pause)
    monthly_categories = build_monthly_categories(counts, daily_categories)
    updated = now.strftime('%b %d, %Y %H:%M')
    outputs = {
        'merged-prs-light.svg': render_svg(counts, updated, dark=False, monthly_categories=monthly_categories),
        'merged-prs-dark.svg': render_svg(counts, updated, dark=True, monthly_categories=monthly_categories),
        'merged-prs.json': json.dumps({
            'timezone': 'America/Bogota',
            'updated': now.isoformat(timespec='seconds'),
            'counts': counts,
            'daily_categories': daily_categories,
            'monthly_categories': monthly_categories,
        }, indent=2) + '\n',
    }
    readme = replace_readme_chart(readme_path.read_text(), readme_chart()) if readme_path else None
    # Fetch and render everything before touching the last successful files.
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output) as staging:
        for name, content in outputs.items():
            Path(staging, name).write_text(content)
        for name in outputs:
            Path(staging, name).replace(output / name)
    if readme_path:
        with tempfile.NamedTemporaryFile(mode='w', dir=readme_path.parent, delete=False) as temporary:
            temporary.write(readme)
        Path(temporary.name).replace(readme_path)
    print(f'Updated {len(counts)} days: {sum(counts.values()):,} merged pull requests.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--owner', default='Lespoir')
    parser.add_argument('--output', type=Path, default=ROOT / 'assets')
    args = parser.parse_args()
    try:
        update(args.owner, args.output, readme_path=ROOT / 'README.md')
    except (RuntimeError, ValueError, KeyError, OSError, subprocess.TimeoutExpired) as error:
        print(f'Chart update stopped: {error}', file=sys.stderr)
        sys.exit(1)
