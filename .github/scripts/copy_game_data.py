"""Copy the server's published files to this repo's "game-data" release.

game-data.yml runs it hourly:
    python copy_game_data.py <the server's catalog.json.gz URL> <owner/repo>
Each file the server serves (the game-data pack, the catalog, the travel map data and the
artwork index with its whole-pack bundle) is copied when its ETag changed, under a name that
holds its SHA-256, so an uploaded file never changes. game-data.json lists them; clients
read it and fall back to the server. The pack is uploaded before the listing that names it, and the previous copy
of each file stays one round so a download already under way can finish."""
import gzip
import hashlib
import json
import re
import subprocess
import sys
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fetch_pack import fetch  # noqa: E402

TAG = 'game-data'
LISTING = 'game-data.json'
AGENT = {'User-Agent': 'data-copy'}


def check_pack(path):
    with zipfile.ZipFile(path) as pack:
        manifest = next((n for n in pack.namelist() if n.endswith('-pack.json') and '/' not in n), None)
        if pack.testzip() is not None or not manifest or json.loads(pack.read(manifest)).get('format') != 1:
            raise SystemExit('the server\'s game-data pack is damaged or not a data pack')


def check_catalog(path):
    data = json.loads(gzip.decompress(path.read_bytes()))
    if not (isinstance(data, dict) and data.get('updated') and isinstance(data.get('records'), list) and data['records']):
        raise SystemExit('the server\'s catalog is not a catalog')


def check_maps(path):
    if not isinstance(json.loads(path.read_bytes()), list):
        raise SystemExit('the server\'s map data is not map data')


# listing key: (the server's file, release name prefix, suffix, connections, check)
FILES = {
    'pack': ('game-data.zip', 'game-data', '.zip', 6, check_pack),
    'catalog': ('catalog.json.gz', 'catalog', '.json.gz', 2, check_catalog),
    'maps': ('maps.json', 'maps', '.json', 1, check_maps),
}
FIELDS = ('file', 'sha256', 'size', 'server_etag')


def head(url):
    """(ETag, size) of a file the server serves, or None when it has none."""
    try:
        with urlopen(Request(url, method='HEAD', headers=AGENT), timeout=30) as response:
            etag, size = response.headers.get('ETag'), response.headers.get('Content-Length', '')
    except HTTPError as error:
        if error.code == 404:
            return None
        raise
    if not etag or not size.isdecimal() or not int(size):
        raise SystemExit(f'The server sent no ETag or length for {url}')
    return etag, int(size)


class Release:
    def __init__(self, repo, run=subprocess.run):
        self.repo, self.run, self.ready = repo, run, False

    def gh(self, *args, output=False):
        result = self.run(['gh', *args, '--repo', self.repo], check=not output, capture_output=output, text=True)
        return result.stdout if output and result.returncode == 0 else None

    def listing(self):
        try:
            data = json.loads(self.gh('release', 'download', TAG, '--pattern', LISTING, '--output', '-', output=True) or '{}')
        except ValueError:
            data = {}
        return data if isinstance(data, dict) else {}

    def upload(self, path):
        if not self.ready:
            if self.gh('release', 'view', TAG, output=True) is None:
                self.gh('release', 'create', TAG, '--prerelease', '--latest=false', '--title', 'Data', '--notes', 'Data files.')
            self.ready = True
        self.gh('release', 'upload', TAG, str(path), '--clobber')

    def prune(self, prefix, suffix, keep):
        raw = self.gh('release', 'view', TAG, '--json', 'assets', output=True) or '{"assets": []}'
        name = re.compile(rf'^{re.escape(prefix)}-[0-9a-f]{{16}}{re.escape(suffix)}$')
        assets = sorted((a for a in json.loads(raw)['assets'] if name.match(a['name'])),
                        key=lambda a: a['createdAt'], reverse=True)
        for asset in assets[2:]:
            if asset['name'] != keep:
                self.gh('release', 'delete-asset', TAG, asset['name'], '--yes')


def copy(base, release, work, head=head, fetch=fetch):
    old = release.listing()
    new, copied = {'format': 1}, []
    for key, (name, prefix, suffix, connections, check) in FILES.items():
        before = old if key == 'pack' else old.get(key) or {}
        served = head(f'{base}/{name}')
        if served is None:
            if key == 'pack':
                print('The server has no game-data pack yet; nothing to copy.')
                return []
            continue  # the listing simply leaves this file to the server
        etag, size = served
        if before.get('server_etag') == etag and all(before.get(f) for f in FIELDS):
            entry = {f: before[f] for f in FIELDS}
        else:
            print(f'Copying the server\'s {name} {etag} ({size / 2**20:.1f} MB)', flush=True)
            path = work / name
            fetch(f'{base}/{name}', etag, size, path, connections)
            check(path)
            sha = hashlib.sha256(path.read_bytes()).hexdigest()
            file = work / f'{prefix}-{sha[:16]}{suffix}'
            path.replace(file)
            release.upload(file)
            copied.append((prefix, suffix, file.name))
            entry = {'file': file.name, 'sha256': sha, 'size': size, 'server_etag': etag}
        if key == 'pack':
            new.update(entry)
        else:
            new[key] = entry
    art = copy_art(base, release, work, old.get('art') or {}, head, fetch)
    if art:
        new['art'], files = art
        copied += files
    if not copied:
        print('The release already has the server\'s files.')
        return []
    new['published'] = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    listing = work / LISTING
    listing.write_text(json.dumps(new, indent=1), encoding='utf-8')
    release.upload(listing)  # after the files it names
    for prefix, suffix, file in copied:
        release.prune(prefix, suffix, file)
    print('Published ' + ', '.join(name for _, _, name in copied))
    return copied


def copy_art(base, release, work, before, head, fetch):
    """The artwork index and the whole-pack bundle it names: (listing entry, copied files),
    or None when the server serves no artwork. Single changed images stay on the server."""
    served = head(f'{base}/art/index.json')
    if served is None:
        return None
    etag, size = served
    bundle = before.get('bundle')
    if (before.get('server_etag') == etag and all(before.get(f) for f in FIELDS)
            and isinstance(bundle, dict) and all(bundle.get(f) for f in FIELDS[:3])):
        return {**{f: before[f] for f in FIELDS}, 'bundle': {f: bundle[f] for f in FIELDS[:3]}}, []
    print(f'Copying the server\'s artwork index {etag}', flush=True)
    index_path = work / 'art-index.json'
    fetch(f'{base}/art/index.json', etag, size, index_path, 1)
    name = json.loads(index_path.read_bytes()).get('bundle', '')
    if not re.fullmatch(r'[0-9a-f]{64}\.json\.gz', name):
        raise SystemExit('the server\'s artwork index names no bundle')
    served = head(f'{base}/art/{name}')
    if served is None:
        raise SystemExit('the server\'s artwork bundle is missing')
    bundle_path = work / 'art-bundle.json.gz'
    fetch(f'{base}/art/{name}', served[0], served[1], bundle_path, 2)
    if hashlib.sha256(bundle_path.read_bytes()).hexdigest() != name[:64]:
        raise SystemExit('the server\'s artwork bundle is damaged')
    copied, entries = [], []
    for path, prefix, suffix in ((bundle_path, 'art-bundle', '.json.gz'), (index_path, 'art-index', '.json')):
        sha = hashlib.sha256(path.read_bytes()).hexdigest()
        file = work / f'{prefix}-{sha[:16]}{suffix}'
        path.replace(file)
        release.upload(file)
        copied.append((prefix, suffix, file.name))
        entries.append({'file': file.name, 'sha256': sha, 'size': file.stat().st_size})
    return {**entries[1], 'server_etag': etag, 'bundle': entries[0]}, copied


if __name__ == '__main__':
    catalog, repo = sys.argv[1:3]
    if not re.fullmatch(r'https://[^\s]+/catalog\.json\.gz', catalog):
        raise SystemExit('SOURCE_URL must be an https address ending in /catalog.json.gz')
    with tempfile.TemporaryDirectory() as work:
        copy(catalog.rsplit('/', 1)[0], Release(repo), Path(work))
