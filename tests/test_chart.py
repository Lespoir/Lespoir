from datetime import date
import json
from pathlib import Path
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from update_chart import (
    CATEGORY_LIVE_START,
    FROZEN_MONTHLY_CATEGORIES,
    PROFILE_START,
    build_monthly_categories,
    classify_pr,
    fetch_counts,
    fetch_daily_categories,
    pct_labels,
    readme_chart,
    render_daily_svg,
    render_svg,
    replace_readme_chart,
    search_for_day,
    update,
    window,
)
from build_page import build


class ChartTests(unittest.TestCase):
    def test_readme_uses_one_full_width_image_without_navigation(self):
        markup = readme_chart()
        self.assertEqual(markup.count('<img '), 1)
        self.assertIn('width="100%"', markup)
        self.assertNotIn('<a ', markup)
        self.assertNotIn('href=', markup)
        self.assertNotIn('Click to explore', markup)
        self.assertIn('assets/merged-prs-dark.svg', markup)
        self.assertNotIn('<pre>', markup)
        self.assertNotIn('Public + private', markup)

    def test_interactive_page_preserves_all_daily_counts_in_both_themes(self):
        with tempfile.TemporaryDirectory() as tmp:
            build(Path(tmp))
            page = (Path(tmp) / 'index.html').read_text()
            snapshot = json.loads((Path(__file__).resolve().parents[1] / 'assets/merged-prs.json').read_text())
            for day, count in snapshot['counts'].items():
                self.assertEqual(page.count(f'{day}: {count} merged PRs</title>'), 2)
            self.assertIn('id="title-light"', page)
            self.assertIn('id="title-dark"', page)
            self.assertNotIn('__LIGHT_CHART__', page)
            self.assertNotIn('Public + private', page)
            self.assertEqual({p.name for p in Path(tmp).iterdir()}, {'index.html', '.nojekyll'})

    def test_refresh_preserves_handwritten_profile_and_rejects_missing_markers(self):
        original = 'Personal introduction\n<!-- PR-CHART:START -->\nold\n<!-- PR-CHART:END -->\nOutput keeps climbing.'
        self.assertEqual(replace_readme_chart(original, 'new'), original.replace('old', 'new'))
        with self.assertRaises(ValueError):
            replace_readme_chart('Personal introduction without markers', 'new')

    def test_bogota_midnight_boundaries_and_leap_day(self):
        query = search_for_day('Lespoir', date(2024, 2, 29))
        self.assertIn('is:pr is:merged author:Lespoir', query)
        self.assertIn('2024-02-29T05:00:00Z..2024-03-01T04:59:59Z', query)
        days = window(date(2024, 3, 1))
        self.assertEqual(len(days), 365)
        self.assertEqual(len(set(days)), 365)
        self.assertIn(date(2024, 2, 29), days)

    def test_counts_above_search_pagination_cap_and_count_only_query(self):
        def request(query):
            self.assertNotIn('nodes', query)
            self.assertNotIn('repository', query)
            return {'viewer': {'login': 'Lespoir'}, 'd0': {'issueCount': 1400}}
        counts = fetch_counts('Lespoir', [date(2026, 11, 20)], request, lambda _: None)
        self.assertEqual(counts, {'2026-11-20': 1400})

    def test_partial_fetch_does_not_replace_existing_chart(self):
        calls = 0

        def request(query, variables=None):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError('API unavailable')
            return {'viewer': {'login': 'Lespoir'}, **{f'd{i}': {'issueCount': 1} for i in range(14)}}

        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)
            original = output / 'merged-prs-light.svg'
            original.write_text('last successful chart')
            with self.assertRaises(RuntimeError):
                update('Lespoir', output, date(2026, 11, 20), request, lambda _: None)
            self.assertEqual(original.read_text(), 'last successful chart')
            self.assertEqual(list(output.iterdir()), [original])

    def test_missing_day_is_not_silently_zero(self):
        with self.assertRaises(RuntimeError):
            fetch_counts('Lespoir', [date(2026, 11, 20)],
                         lambda _: {'viewer': {'login': 'Lespoir'}}, lambda _: None)

    def test_wrong_account_rejected(self):
        with self.assertRaises(RuntimeError):
            fetch_counts('Lespoir', [date(2026, 11, 20)],
                         lambda _: {'viewer': {'login': 'someone-else'}}, lambda _: None)

    def test_deterministic_pr_classifier(self):
        self.assertEqual(classify_pr('feat(finance): add monthly summary'), 'feature')
        self.assertEqual(classify_pr('feat!: drop legacy format'), 'feature')
        self.assertEqual(classify_pr('fix(api): handle missing tenant header'), 'bugfix')
        self.assertEqual(classify_pr('revert: undo broken migration'), 'bugfix')
        self.assertEqual(classify_pr('refactor(core): simplify scheduler'), 'enhancement')
        self.assertEqual(classify_pr('chore(lint): tighten eslint rule'), 'enhancement')
        self.assertEqual(classify_pr('perf(db): add covering index'), 'enhancement')
        self.assertEqual(classify_pr('docs(adr): document runner setup'), 'enhancement')
        self.assertEqual(classify_pr('test(sync): cover retry path'), 'enhancement')
        self.assertEqual(classify_pr('ci(deploy): cache build artifacts'), 'enhancement')
        self.assertEqual(classify_pr('Unset reserved concurrency', branch='fix/lambda-concurrency'), 'bugfix')
        self.assertEqual(classify_pr('Allow spot runners', branch='feat/aws-runners'), 'feature')
        self.assertEqual(classify_pr('Record LinkedIn post', branch='docs/linkedin'), 'enhancement')
        self.assertEqual(classify_pr('Emergency patch', labels=['hotfix']), 'bugfix')
        self.assertEqual(classify_pr('Add retry helper'), 'feature')
        self.assertEqual(classify_pr('Make alerts clearer'), 'enhancement')

    def test_percentage_rounding_sums_to_100(self):
        self.assertEqual(sum(pct_labels([121, 82, 96])), 100)
        self.assertEqual(pct_labels([121, 82, 96]), [41, 27, 32])
        self.assertEqual(sum(pct_labels([1, 1, 1])), 100)
        self.assertEqual(pct_labels([0, 0, 0]), [0, 0, 0])

    def test_incremental_daily_category_cache_reuses_closed_days_and_discards_metadata(self):
        counts = {
            '2026-12-01': 3,
            '2026-12-02': 0,
            '2026-12-22': 2,
            '2026-12-23': 1,
        }
        existing = {
            '2026-12-01': {'feature': 1, 'enhancement': 1, 'bugfix': 1},
            '2026-12-22': {'feature': 2, 'enhancement': 0, 'bugfix': 0},
        }
        fetched_queries = []

        def request(query, variables=None):
            fetched_queries.append(variables['q'])
            if '2026-12-22' in variables['q']:
                return {
                    'viewer': {'login': 'Lespoir'},
                    'search': {
                        'issueCount': 2,
                        'pageInfo': {'hasNextPage': False, 'endCursor': None},
                        'nodes': [
                            {'title': 'feat(secret-proj): add private thing', 'headRefName': 'feat/x', 'labels': {'nodes': []}},
                            {'title': 'fix(secret-proj): fix bug', 'headRefName': 'fix/y', 'labels': {'nodes': []}},
                        ],
                    },
                }
            return {
                'viewer': {'login': 'Lespoir'},
                'search': {
                    'issueCount': 1,
                    'pageInfo': {'hasNextPage': False, 'endCursor': None},
                    'nodes': [
                        {'title': 'chore(secret-proj): tidy config', 'headRefName': 'chore/z', 'labels': {'nodes': []}},
                    ],
                },
            }

        daily = fetch_daily_categories('Lespoir', counts, date(2026, 12, 23), existing, request, lambda _: None)
        # 2026-12-01 reused from cache, 2026-12-02 zero-skipped, only 22 and 23 fetched
        self.assertEqual(len(fetched_queries), 2)
        self.assertEqual(daily['2026-12-01'], {'feature': 1, 'enhancement': 1, 'bugfix': 1})
        self.assertEqual(daily['2026-12-02'], {'feature': 0, 'enhancement': 0, 'bugfix': 0})
        self.assertEqual(daily['2026-12-22'], {'feature': 1, 'enhancement': 0, 'bugfix': 1})
        self.assertEqual(daily['2026-12-23'], {'feature': 0, 'enhancement': 1, 'bugfix': 0})
        self.assertNotIn('secret-proj', json.dumps(daily))

    def test_svg_carries_exact_daily_counts_in_both_themes(self):
        counts = {d.isoformat(): (i % 30) for i, d in enumerate(window(date(2026, 11, 20)))}
        for dark in (False, True):
            svg = render_daily_svg(counts, 'Nov 20, 2026 16:00', dark)
            root = ET.fromstring(svg)
            ns = {'s': 'http://www.w3.org/2000/svg'}
            titles = root.findall('.//s:rect/s:title', ns)
            self.assertEqual(len(titles), 365)
            self.assertEqual(titles[-1].text, '2026-11-20: 4 merged PRs')
            self.assertIn(f'{sum(counts.values()):,} merged pull requests', svg)
            for rect in root.findall('.//s:rect', ns):
                self.assertLessEqual(float(rect.attrib['x']) + float(rect.attrib['width']), 760)
            self.assertNotIn('http://github', svg)

    def test_grouped_monthly_bars_preserve_counts_percentages_and_bounds(self):
        end = date(2026, 12, 23)
        counts = {d.isoformat(): 1 for d in window(end)}
        daily_categories = {
            d.isoformat(): {'feature': 2, 'enhancement': 1, 'bugfix': 1}
            for d in window(end)
            if d >= CATEGORY_LIVE_START
        }
        monthly_categories = build_monthly_categories(counts, daily_categories)
        self.assertEqual(monthly_categories['2026-08'], FROZEN_MONTHLY_CATEGORIES['2026-08'])
        self.assertEqual(monthly_categories['2026-12'], {'feature': 46, 'enhancement': 23, 'bugfix': 23})

        for dark in (False, True):
            svg = render_svg(counts, 'Dec 23, 2026 13:45', dark=dark, monthly_categories=monthly_categories)
            root = ET.fromstring(svg)
            bars = root.findall('.//{http://www.w3.org/2000/svg}rect[@data-category]')
            self.assertEqual(len(bars), 5 * 3)
            by_month = {}
            for bar in bars:
                ym = bar.get('data-month')
                cat = bar.get('data-category')
                by_month.setdefault(ym, {})[cat] = int(bar.get('data-count'))
                self.assertLessEqual(float(bar.get('x')) + float(bar.get('width')), 756)
                self.assertGreaterEqual(float(bar.get('y')), 86)
                self.assertGreaterEqual(float(bar.get('height')), 0)
            self.assertEqual(by_month, monthly_categories)
            bg_rect = root.find('{http://www.w3.org/2000/svg}rect')
            self.assertIsNone(bg_rect.get('stroke'))
            for ym in monthly_categories:
                pcts = [int(bar.get('data-pct')) for bar in bars if bar.get('data-month') == ym]
                self.assertEqual(sum(pcts), 100)
            self.assertEqual(bars[-1].get('data-partial'), 'true')
            self.assertEqual(bars[0].get('data-partial'), 'false')
            self.assertIn('Monthly PRs by type', svg)
            self.assertIn('Features', svg)
            self.assertIn('Enhancements', svg)
            self.assertIn('Bugfixes', svg)

    def test_empty_activity_keeps_month_labels_and_zero_baseline(self):
        counts = {d.isoformat(): 0 for d in window(date(2026, 12, 23))}
        monthly_categories = {f'2026-{m:02d}': {'feature': 0, 'enhancement': 0, 'bugfix': 0} for m in range(8, 13)}
        svg = render_svg(counts, 'Dec 23, 2026 13:45', monthly_categories=monthly_categories)
        root = ET.fromstring(svg)
        bars = root.findall('.//{http://www.w3.org/2000/svg}rect[@data-category]')
        self.assertEqual(len(bars), 15)
        self.assertTrue(all(float(bar.get('height')) == 0 for bar in bars))
        self.assertTrue(all(int(bar.get('data-pct')) == 0 for bar in bars))


if __name__ == '__main__':
    unittest.main()
