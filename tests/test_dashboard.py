"""Dynamic dashboard: indexes cover scans + crawls, shell has all views."""
import json
import os
import sys
import tempfile
import unittest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
SCRIPTS_DIR = os.path.join(REPO_ROOT, 'scripts')
sys.path.insert(0, SCRIPTS_DIR)
import update_html


def _write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(data, f)


class TestDashboardIndexes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        page = {'url': 'https://example.com/', 'depth': 0, 'title': 'Ex',
                'crawl_timestamp': '2026-01-02T03:04:05', 'status_code': 200}
        _write(os.path.join(self.tmp, 'data/results.json'), [page])
        _write(os.path.join(self.tmp, 'data/archive/results_20260102_030405.json'),
               [page])
        _write(os.path.join(self.tmp, 'data/archive/results_20250101_000000.json'),
               [])
        os.makedirs(os.path.join(self.tmp, 'data/history'), exist_ok=True)
        with open(os.path.join(self.tmp, 'data/history/crawl_history.csv'),
                  'w') as f:
            f.write('2025-01-01 00:00:03,https://old.example,2,50,1,completed\n')
        scan = {'target': {'display': 'example.com', 'kind': 'domain'},
                'input': 'example.com', 'scanned_at': '2026-01-02T04:00:00+00:00',
                'sections': {}}
        _write(os.path.join(self.tmp, 'data/scan.json'), scan)
        _write(os.path.join(self.tmp, 'data/scans/20260102T040000Z-example-com.json'),
               scan)

    def test_crawl_index_latest_deduped_and_empty_labelled(self):
        idx = update_html.build_crawl_index(self.tmp)
        self.assertEqual(len(idx), 2)  # latest == archive copy, not duplicated
        self.assertEqual(idx[0]['label'], 'example.com')
        self.assertTrue(idx[0]['latest'])
        self.assertEqual(idx[1]['pages'], 0)
        self.assertEqual(idx[1]['label'], 'old.example')

    def test_scan_index_from_files_when_index_missing(self):
        idx = update_html.build_scan_index(self.tmp)
        self.assertEqual(len(idx), 1)
        self.assertEqual(idx[0]['target'], 'example.com')
        self.assertEqual(idx[0]['path'],
                         'data/scans/20260102T040000Z-example-com.json')

    def test_update_html_writes_shell_and_indexes(self):
        update_html.update_html(self.tmp)
        html = open(os.path.join(self.tmp, 'index.html')).read()
        for marker in ['Latest Scan', 'Latest Crawl', 'Past Scans',
                       'Past Crawls', 'scan-select', 'crawl-select',
                       'data/scans/index.json', 'data/crawls/index.json',
                       'no-store']:
            self.assertIn(marker, html)
        crawls = json.load(open(os.path.join(
            self.tmp, 'data/crawls/index.json')))
        scans = json.load(open(os.path.join(
            self.tmp, 'data/scans/index.json')))
        self.assertEqual(len(crawls), 2)
        self.assertEqual(len(scans), 1)


class TestRealRepoIndexes(unittest.TestCase):
    def test_real_indexes_nonempty_and_paths_exist(self):
        for name in ['data/scans/index.json', 'data/crawls/index.json']:
            idx = json.load(open(os.path.join(REPO_ROOT, name)))
            self.assertTrue(idx, name)
            for entry in idx:
                self.assertTrue(os.path.exists(
                    os.path.join(REPO_ROOT, entry['path'])), entry)


if __name__ == '__main__':
    unittest.main()
