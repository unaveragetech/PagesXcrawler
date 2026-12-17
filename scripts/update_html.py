"""Generate the dynamic PagesXcrawler dashboard and its data indexes.

The dashboard (root ``index.html``) is a static shell copied from
``scripts/dashboard_template.html``.  At runtime it fetches, cache-busted:

  - ``data/scans/index.json``   every deep-scan report (newest first)
  - ``data/crawls/index.json``  every crawl archive   (newest first)

and renders Latest Scan / Latest Crawl / Past Scans / Past Crawls views with
selectors to change which report is loaded.  Nothing is baked into the HTML,
so a scan-only or crawl-only commit can never leave the dashboard showing
stale or missing data: whichever workflow ran, it regenerates both indexes
and the shell, and the page reads the freshest JSON on every load.

``update_html()`` is called by the crawl workflow, the scan workflow, the
visualizations step and the post-crawl workflow, so regeneration always
preserves the dynamic dashboard.
"""

import ast
import csv
import glob
import json
import os
import re
from datetime import datetime
from urllib.parse import urlparse

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
DATA_DIR = os.path.join(BASE_DIR, 'data')
TEMPLATE_PATH = os.path.join(os.path.dirname(__file__), 'dashboard_template.html')


def load_results(json_path, csv_path):
    """Load crawl results from JSON (primary) or CSV (fallback)."""
    if os.path.exists(json_path):
        try:
            with open(json_path, 'r', encoding='utf-8') as json_file:
                data = json.load(json_file)
                if isinstance(data, list):
                    return [row for row in data
                            if isinstance(row, dict) and row.get('url')]
        except Exception as e:
            print(f"Warning: failed to load JSON results: {e}")

    results = []
    if os.path.exists(csv_path):
        try:
            with open(csv_path, 'r', encoding='utf-8') as csv_file:
                reader = csv.DictReader(csv_file)
                for row in reader:
                    if row.get('url'):
                        for key in ['h1_tags', 'h2_tags', 'link_texts']:
                            if isinstance(row.get(key), str):
                                try:
                                    row[key] = (ast.literal_eval(row[key])
                                                if row[key] else [])
                                except Exception:
                                    row[key] = []
                        results.append(row)
        except Exception as e:
            print(f"Warning: failed to load CSV results: {e}")
    return results


def _read_json(path, default):
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return default


def _write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(data, f, indent=1)
        f.write('\n')


def _history_rows(base_dir):
    """Parse data/history/crawl_history.csv -> list of dicts (oldest first)."""
    path = os.path.join(base_dir, 'data', 'history', 'crawl_history.csv')
    rows = []
    if not os.path.exists(path):
        return rows
    with open(path, encoding='utf-8', errors='replace') as f:
        for line in f:
            # timestamp,url,depth,max_pages,pages,status (url may contain ,)
            m = re.match(r'^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),(.*)$',
                         line.strip())
            if not m:
                continue
            ts, rest = m.group(1), m.group(2)
            fields = rest.rsplit(',', 4)
            if len(fields) != 5:
                continue
            url, depth, max_pages, pages, status = [x.strip() for x in fields]
            rows.append({'timestamp': ts, 'url': url, 'depth': depth,
                         'max_pages': max_pages, 'pages': pages,
                         'status': status})
    return rows


def _archive_timestamp(filename):
    m = re.search(r'results_(\d{8})_(\d{6})\.json$', filename)
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1) + m.group(2), '%Y%m%d%H%M%S')
    except ValueError:
        return None


def build_crawl_index(base_dir=BASE_DIR):
    """Index every crawl: latest results.json + all data/archive/*.json.

    Newest first.  Each entry: {file, path, label, target_url, crawled_at,
    pages, latest}.  Empty archives (0 pages) are kept and labelled from the
    crawl history so they are visible instead of silently missing.
    """
    data_dir = os.path.join(base_dir, 'data')
    history = _history_rows(base_dir)
    used_history = set()
    entries = []

    def history_for(when):
        """Nearest unused history row within 10 minutes of `when`."""
        best, best_delta = None, None
        for i, row in enumerate(history):
            if i in used_history:
                continue
            try:
                row_when = datetime.strptime(row['timestamp'],
                                             '%Y-%m-%d %H:%M:%S')
            except ValueError:
                continue
            delta = abs((row_when - when).total_seconds())
            if delta <= 600 and (best_delta is None or delta < best_delta):
                best, best_delta = i, delta
        if best is not None:
            used_history.add(best)
            return history[best]
        return None

    def entry_for(path, rel_path, when_hint=None, latest=False):
        pages = _read_json(path, [])
        if not isinstance(pages, list):
            pages = []
        pages = [p for p in pages if isinstance(p, dict)]
        target_url = pages[0].get('url') if pages else None
        crawled_at = None
        if pages:
            stamps = [p.get('crawl_timestamp') for p in pages
                      if p.get('crawl_timestamp')]
            crawled_at = max(stamps) if stamps else None
        when = when_hint
        if crawled_at:
            try:
                when = datetime.fromisoformat(str(crawled_at))
            except ValueError:
                pass
        hist = history_for(when) if when else None
        if not target_url and hist:
            target_url = hist['url']
        if not crawled_at and when:
            crawled_at = when.isoformat()
        label = urlparse(target_url).netloc if target_url else os.path.basename(path)
        return {
            'file': os.path.basename(path),
            'path': rel_path.replace(os.sep, '/'),
            'label': label or os.path.basename(path),
            'target_url': target_url,
            'crawled_at': crawled_at,
            'pages': len(pages),
            'latest': latest,
            '_sort': crawled_at or '',
        }

    archive_paths = sorted(glob.glob(os.path.join(data_dir, 'archive',
                                                 'results_*.json')))
    for path in archive_paths:
        entries.append(entry_for(
            path, os.path.relpath(path, base_dir),
            when_hint=_archive_timestamp(os.path.basename(path))))

    latest_path = os.path.join(data_dir, 'results.json')
    if os.path.exists(latest_path):
        latest = entry_for(latest_path, 'data/results.json', latest=True)
        # The crawl workflow archives a copy of the latest results; avoid
        # listing the identical crawl twice.
        duplicate = any(
            e['pages'] == latest['pages']
            and e['target_url'] == latest['target_url']
            and (e['crawled_at'] or '')[:16] == (latest['crawled_at'] or '')[:16]
            for e in entries)
        if not duplicate:
            entries.append(latest)
        elif entries:
            # Mark the archived copy as the latest instead.
            newest = max(entries, key=lambda e: e['_sort'])
            newest['latest'] = True

    entries.sort(key=lambda e: e['_sort'], reverse=True)
    for e in entries:
        e.pop('_sort', None)
    return entries


def build_scan_index(base_dir=BASE_DIR):
    """Normalise data/scans/index.json (newest first, with repo-relative path).

    Falls back to scanning data/scans/*.json, then data/scan.json, so the
    dashboard still shows the latest scan if the index was never written.
    """
    data_dir = os.path.join(base_dir, 'data')
    scans_dir = os.path.join(data_dir, 'scans')
    index = _read_json(os.path.join(scans_dir, 'index.json'), [])
    if not isinstance(index, list):
        index = []
    seen = {e.get('file') for e in index if isinstance(e, dict)}

    for path in sorted(glob.glob(os.path.join(scans_dir, '*.json'))):
        name = os.path.basename(path)
        if name == 'index.json' or name in seen:
            continue
        report = _read_json(path, {})
        if not isinstance(report, dict) or not report.get('target'):
            continue
        index.append({
            'target': report['target'].get('display') or report.get('input'),
            'kind': report['target'].get('kind'),
            'scanned_at': report.get('scanned_at'),
            'file': name,
            'blocked': report.get('blocked'),
        })
        seen.add(name)

    if not index:
        latest = _read_json(os.path.join(data_dir, 'scan.json'), {})
        if isinstance(latest, dict) and latest.get('target'):
            index.append({
                'target': latest['target'].get('display') or latest.get('input'),
                'kind': latest['target'].get('kind'),
                'scanned_at': latest.get('scanned_at'),
                'file': None,
                'path': 'data/scan.json',
                'blocked': latest.get('blocked'),
            })

    for e in index:
        if isinstance(e, dict) and e.get('file') and not e.get('path'):
            e['path'] = 'data/scans/' + e['file']
    index = [e for e in index if isinstance(e, dict)]
    index.sort(key=lambda e: e.get('scanned_at') or '', reverse=True)
    return index


def update_html(base_dir=BASE_DIR):
    """Write both indexes and the dynamic dashboard shell to index.html."""
    data_dir = os.path.join(base_dir, 'data')
    crawl_index = build_crawl_index(base_dir)
    scan_index = build_scan_index(base_dir)
    _write_json(os.path.join(data_dir, 'crawls', 'index.json'), crawl_index)
    if scan_index:
        _write_json(os.path.join(data_dir, 'scans', 'index.json'), scan_index)

    with open(TEMPLATE_PATH, encoding='utf-8') as f:
        html = f.read()
    index_path = os.path.join(base_dir, 'index.html')
    with open(index_path, 'w', encoding='utf-8') as f:
        f.write(html)
    print(f"Dashboard written: {len(scan_index)} scan(s), "
          f"{len(crawl_index)} crawl(s) indexed.")
    return {'scans': scan_index, 'crawls': crawl_index}


if __name__ == '__main__':
    update_html()
