#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Checks catalog.json, the list of apps Solanum installs.

Offline (always): the schema; unique ids; title IDs in the console's form (four letters, five digits), each one
app's, unless a later app says it `shares` it with the one listed first (two apps of one title ID: a console holds one
of them); a repository in owner/name form; a known category; a license (an SPDX identifier, the license's own name,
or "none stated"); a file pattern that names a release's file ({version} is the tag without a leading v, {content}
the tag as a content version); and what the pin workflow and the authors add: tags (lowercase), an author, a data
folder (one folder of its own directly in /data, none the console, the HEN, ShadowMountPlus or Solanum keeps), the
release channel ("newest"), whether it needs the player's own game files, stars, and pinned releases (a tag, the file
the pattern names for it, its size and a lowercase SHA-256, the name in its param.json, and notes Solanum can hold).
An app's icon is optional: {"path": "icons/<name>.png", "sha256", "size"}, a PNG in this repository's icons/ folder of
at most 256x256 pixels and under 128 KiB, whose size and SHA-256 are the ones the entry gives (Solanum checks the
download against them, and keeps the icon under its SHA-256).

Online (--online): for every app, the repository's latest release (not a draft or a pre-release; for a "newest"
channel, the newest release that has the app's file, pre-releases included) has the app's file, and Solanum can check
it: the release's checksum file names it, GitHub keeps a digest of it, or the catalog pins it.
When the catalog pins that very release, the file GitHub lists is the pinned one (its size, and its digest when GitHub
keeps one): a file replaced after it was pinned fails. A newer release that has neither a checksum nor a pin yet is a
warning (the pin workflow pins it on its next run; Solanum offers the pinned one meanwhile). Set GITHUB_TOKEN for
GitHub's higher rate limit.
"""
import hashlib
import json
import os
import re
import struct
import sys
import urllib.error
import urllib.parse
import urllib.request
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pin_catalog import LIST, NOTES_BYTES, pattern_name  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
REQUIRED = ('id', 'name', 'category', 'summary', 'title_id', 'repo', 'asset', 'folder', 'checksums',
            'attested', 'license')
CATEGORIES = {'emulator', 'media', 'streaming', 'game', 'tool', 'store'}
CHANNELS = {'newest'}
NO_LICENSE = 'none stated'  # an app whose repository states no license: Solanum and the site say "No license"
TITLE_ID = re.compile(r'^[A-Z]{4}[0-9]{5}$')
REPO = re.compile(r'^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$')
ID = re.compile(r'^[a-z0-9-]+$')
NAME = re.compile(r'^[A-Za-z0-9_-][A-Za-z0-9._-]*$')
SHA256 = re.compile(r'^[0-9a-f]{64}$')
# The same folders as Solanum's catalog.c and its install helper's data_folder_allowed.
KEPT = {'homebrew', 'etahen', 'solanum', 'self-update', 'system', 'shadowmountplus', 'shadowmount', 'payloads', 'lapy',
        'user', 'app', 'apps', 'savedata', 'pkg', 'games', 'tmp', 'temp', 'data', 'mnt', 'usb', 'ext', 'ftp', 'elfldr',
        'ps5_autoloader', 'itemzflow', 'prosperostore', 'sandbox'}
# An app's icon (optional): a PNG in icons/, as Solanum reads it (catalog.c): the path, at most 95 bytes; the file at
# most 256x256 pixels and under 128 KiB.
ICON_PATH = re.compile(r'^icons/[a-z0-9][a-z0-9._-]*\.png$')
ICON_PATH_BYTES = 95
ICON_PIXELS = 256
ICON_BYTES = 128 * 1024
ICON_KEYS = {'path', 'sha256', 'size'}
STORE_CDN_BASE = 'https://nightly-store.nightly-ps5.workers.dev'
TAG_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$')
PNG_SIGNATURE = b'\x89PNG\r\n\x1a\n'
warnings = []


def valid_https_url(url):
    """Mirrors Solanum's catalog_source_url_valid(): strict lowercase https://, dotted ASCII host, no @/port/brackets/.."""
    if not isinstance(url, str) or not url.startswith('https://') or len(url.encode('utf-8')) > 255:
        return False
    if any(ord(c) <= 0x20 or ord(c) >= 0x7f or c in ('\\', '@') for c in url):
        return False
    if '..' in url:
        return False
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != 'https' or not parts.netloc or parts.username is not None or parts.password is not None:
        return False
    if ':' in parts.netloc or '[' in parts.netloc or ']' in parts.netloc:
        return False
    host = parts.netloc
    if '.' not in host or host.startswith('.') or host.endswith('.') or '..' in host:
        return False
    return bool(re.fullmatch(r'[A-Za-z0-9.-]+', host))


def parse_content_length(headers):
    raw = headers.get('Content-Length')
    if raw is None:
        return None
    raw = raw.strip()
    if not raw.isdigit():
        return None
    return int(raw)


def fail(message):
    print(f'FAIL: {message}')
    sys.exit(1)


def check_pin(app, pin, what):
    for key in ('tag', 'asset', 'size', 'sha256'):
        if key not in pin:
            fail(f'{app["id"]}: {what} has no {key}')
    if not SHA256.match(pin['sha256']):
        fail(f'{app["id"]}: {what}\'s sha256 is not 64 lowercase hex digits')
    if not isinstance(pin['size'], int) or not 0 < pin['size'] <= 0x80000000:
        fail(f'{app["id"]}: {what}\'s size is not a size')
    if 'content_version' in pin and not re.fullmatch(r'\d{2}\.\d{3}\.\d{3}', pin['content_version']):
        fail(f'{app["id"]}: {what}\'s content_version is not a content version (01.002.003)')
    if 'title_name' in pin and (not isinstance(pin['title_name'], str) or len(pin['title_name'].encode('utf-8')) > 63):
        fail(f'{app["id"]}: {what}\'s title_name is not text of at most 63 bytes')
    if 'prerelease' in pin and not isinstance(pin['prerelease'], bool):
        fail(f'{app["id"]}: {what}\'s prerelease is true or false')
    if not isinstance(pin['tag'], str) or not TAG_RE.match(pin['tag']) or '..' in pin['tag']:
        fail(f'{app["id"]}: {what}\'s tag {pin["tag"]!r} is not a safe tag')
    if pattern_name(app['asset'], pin['tag']) != pin['asset']:
        fail(f'{app["id"]}: {what} pins {pin["asset"]}, but the pattern names {pattern_name(app["asset"], pin["tag"])} '
             f'for {pin["tag"]}')


def png_size(data):
    """A PNG's (width, height), its chunks walked and their CRCs checked: IHDR first, IEND last. ValueError when it
    isn't one."""
    if not data.startswith(PNG_SIGNATURE):
        raise ValueError('not a PNG')
    at, size, first, ended = len(PNG_SIGNATURE), None, True, False
    while at < len(data):
        if ended or at + 12 > len(data):
            raise ValueError('bytes after its end, or a chunk cut short')
        length, kind = struct.unpack('>I4s', data[at:at + 8])
        body = data[at + 8:at + 8 + length]
        if len(body) != length or at + 12 + length > len(data):
            raise ValueError(f'its {kind!r} chunk is cut short')
        if struct.unpack('>I', data[at + 8 + length:at + 12 + length])[0] != zlib.crc32(kind + body):
            raise ValueError(f'its {kind!r} chunk\'s CRC is wrong')
        if first:
            if kind != b'IHDR' or length != 13:
                raise ValueError('its first chunk is not IHDR')
            size = struct.unpack('>II', body[:8])
            first = False
        ended = kind == b'IEND'
        at += 12 + length
    if not ended:
        raise ValueError('it has no IEND')
    return size


def check_icon(app, root):
    """An app's icon: a PNG in icons/ of at most 256x256 pixels and under 128 KiB, of the entry's size and SHA-256."""
    icon = app['icon']
    if not isinstance(icon, dict) or set(icon) != ICON_KEYS:
        fail(f'{app["id"]}: icon is {{"path", "sha256", "size"}} and nothing else')
    path = icon['path']
    if not isinstance(path, str) or not ICON_PATH.match(path) or '..' in path or \
            len(path.encode('utf-8')) > ICON_PATH_BYTES:
        fail(f'{app["id"]}: icon path {path!r} is not icons/<lowercase name>.png of at most {ICON_PATH_BYTES} bytes')
    if not isinstance(icon['sha256'], str) or not SHA256.match(icon['sha256']):
        fail(f'{app["id"]}: icon sha256 is not 64 lowercase hex digits')
    if not isinstance(icon['size'], int) or isinstance(icon['size'], bool) or not 0 < icon['size'] < ICON_BYTES:
        fail(f'{app["id"]}: icon size is not a size under {ICON_BYTES} bytes')
    file = Path(root) / path
    if not file.is_file():
        fail(f'{app["id"]}: icon {path} is not in the repository')
    data = file.read_bytes()
    if len(data) >= ICON_BYTES:
        fail(f'{app["id"]}: icon {path} is {len(data)} bytes; it must be under {ICON_BYTES}')
    try:
        width, height = png_size(data)
    except ValueError as error:
        fail(f'{app["id"]}: icon {path} is not a PNG Solanum can read: {error}')
    if not (0 < width <= ICON_PIXELS and 0 < height <= ICON_PIXELS):
        fail(f'{app["id"]}: icon {path} is {width}x{height}; at most {ICON_PIXELS}x{ICON_PIXELS}')
    if len(data) != icon['size']:
        fail(f'{app["id"]}: icon {path} is {len(data)} bytes, the entry says {icon["size"]}')
    digest = hashlib.sha256(data).hexdigest()
    if digest != icon['sha256']:
        fail(f'{app["id"]}: icon {path} hashes to {digest}, the entry says {icon["sha256"]}')


def check_offline(catalog, root=ROOT):
    if catalog.get('schema') != 1:
        fail('schema must be 1')
    apps = catalog.get('apps')
    if not isinstance(apps, list) or not apps:
        fail('apps must be a non-empty list')
    if len(apps) > 256:
        fail('Solanum reads 256 apps at most')
    seen_ids, seen_titles = set(), {}
    for app in apps:
        missing = [key for key in REQUIRED if key not in app]
        if missing:
            fail(f'{app.get("id", "?")}: missing {", ".join(missing)}')
        if not ID.match(app['id']):
            fail(f'{app["id"]}: id is not lowercase letters, digits and -')
        if app['id'] in seen_ids:
            fail(f'{app["id"]}: id listed twice')
        if 'shares' in app:
            # Two apps of one title ID (a fork and the app it came from): the later one says so, naming the first.
            first = seen_titles.get(app['title_id'])
            if first is None or first['id'] != app['shares'] or 'shares' in first:
                fail(f'{app["id"]}: shares names {app["shares"]}, which must be listed before it, with its title ID '
                     f'{app["title_id"]}, and share no other app\'s')
        elif app['title_id'] in seen_titles:
            fail(f'{app["id"]}: title ID {app["title_id"]} already belongs to another app (an app of the same title ID '
                 f'says so with shares)')
        seen_ids.add(app['id'])
        seen_titles.setdefault(app['title_id'], app)
        if not TITLE_ID.match(app['title_id']):
            fail(f'{app["id"]}: title ID {app["title_id"]} is not four letters and five digits')
        if not REPO.match(app['repo']):
            fail(f'{app["id"]}: repo {app["repo"]} is not owner/name')
        if app['category'] not in CATEGORIES:
            fail(f'{app["id"]}: category {app["category"]} is not one of {sorted(CATEGORIES)}')
        if not app['license'].strip():
            fail(f'{app["id"]}: no license')
        if not isinstance(app['attested'], bool) or not isinstance(app.get('family', False), bool) or \
                not isinstance(app.get('needs_game_files', False), bool) or \
                not isinstance(app.get('solanum_exclusive', False), bool):
            fail(f'{app["id"]}: attested, family, needs_game_files and solanum_exclusive are true or false')
        if app.get('solanum_exclusive') and not app.get('family'):
            fail(f'{app["id"]}: solanum_exclusive is only for Nightshade family apps')
        if app.get('solanum_exclusive') and 'release' not in app:
            fail(f'{app["id"]}: solanum_exclusive app must have a pinned release')
        if 'source_url' in app and not valid_https_url(app['source_url']):
            fail(f'{app["id"]}: source_url must be a strict https:// URL of at most 255 bytes')
        if 'channel' in app and app['channel'] not in CHANNELS:
            fail(f'{app["id"]}: channel is one of {sorted(CHANNELS)}, or left out for GitHub\'s latest release')
        if not pattern_name(app['asset'], 'v1.0.0'):
            fail(f'{app["id"]}: asset {app["asset"]} can\'t name a release\'s file')
        if app['folder'] != '.' and not NAME.match(app['folder']):
            fail(f'{app["id"]}: folder {app["folder"]} can\'t be a folder\'s name')
        if not NAME.match(app['checksums']):
            fail(f'{app["id"]}: checksums {app["checksums"]} can\'t name a release\'s file')
        for key, size in (('name', 63), ('summary', 255), ('author', 47), ('license', 63)):
            if key in app and (not isinstance(app[key], str) or len(app[key].encode('utf-8')) > size):
                fail(f'{app["id"]}: {key} is not text of at most {size} bytes')
        tags = app.get('tags', [])
        if not isinstance(tags, list) or len(tags) > 8 or not all(isinstance(t, str) and ID.match(t) and len(t) < 24
                                                                   for t in tags):
            fail(f'{app["id"]}: tags are up to eight lowercase words (letters, digits, -)')
        if 'data' in app:
            name = app['data'][6:] if app['data'].startswith('/data/') else ''
            if not NAME.match(name) or name.lower() in KEPT or len(app['data']) > 70:
                fail(f'{app["id"]}: data {app["data"]} is not a folder of its own directly in /data')
        if 'icon' in app:
            check_icon(app, root)
        if 'stars' in app and (not isinstance(app['stars'], int) or app['stars'] < 0):
            fail(f'{app["id"]}: stars is a count')
        if 'release' in app:
            check_pin(app, app['release'], 'its release')
            if len(app['release'].get('notes', '').encode('utf-8')) > NOTES_BYTES:
                fail(f'{app["id"]}: its release notes are longer than {NOTES_BYTES} bytes')
        pins = app.get('pins', [])
        if pins and 'release' not in app:
            fail(f'{app["id"]}: older pins without a pinned release')
        for i, pin in enumerate(pins):
            check_pin(app, pin, f'pin {i}')
    for key in ('tips', 'eggs'):
        lines = catalog.get(key, [])
        if not all(isinstance(line, str) and line.strip() for line in lines):
            fail(f'every entry of {key} must be text')
    return apps


def get(url):
    request = urllib.request.Request(url, headers={'Accept': 'application/vnd.github+json',
                                                   'User-Agent': 'solanum-catalog-check'})
    token = os.environ.get('GITHUB_TOKEN')
    if token and url.startswith('https://api.github.com/'):
        request.add_header('Authorization', f'Bearer {token}')
    with urllib.request.urlopen(request, timeout=30) as response:
        return response.read()


def newest_release(app):
    """The release Solanum offers for an app: GitHub's latest release; for a "newest" channel, the newest release (not a
    draft) that has the app's file."""
    if app.get('channel') != 'newest':
        return json.loads(get(f'https://api.github.com/repos/{app["repo"]}/releases/latest'))
    releases = json.loads(get(f'https://api.github.com/repos/{app["repo"]}/releases?per_page={LIST}'))
    for release in releases:
        name = pattern_name(app['asset'], release['tag_name'])
        if not release.get('draft') and name and any(a['name'] == name and a.get('state', 'uploaded') == 'uploaded'
                                                     for a in release['assets']):
            return release
    fail(f'{app["id"]}: none of its newest {LIST} releases has {app["asset"]}')


def check_online(apps):
    for app in apps:
        if app.get('solanum_exclusive'):
            pinned = app.get('release') or {}
            if not pinned.get('tag') or not pinned.get('asset'):
                fail(f'{app["id"]}: solanum_exclusive app must have a pinned release')
            tag, asset = pinned['tag'], pinned['asset']
            url = (f'{STORE_CDN_BASE}/v1/releases/{urllib.parse.quote(app["id"], safe="")}/'
                   f'{urllib.parse.quote(tag, safe="")}/{urllib.parse.quote(asset, safe="")}')
            req = urllib.request.Request(url, method='HEAD', headers={
                'X-Solanum-Client': '1',
                'User-Agent': 'solanum-catalog-check (Solanum)',
            })
            try:
                with urllib.request.urlopen(req, timeout=30) as response:
                    length = parse_content_length(response.headers)
            except urllib.error.URLError as error:
                fail(f'{app["id"]}: nightly-store check failed for {tag}/{asset}: {error}')
            if length is None:
                fail(f'{app["id"]}: nightly-store returned missing or invalid Content-Length for {tag}/{asset}')
            if length != pinned['size']:
                fail(f'{app["id"]}: {tag}/{asset} on nightly-store is {length} bytes, pinned {pinned["size"]}')
            if app.get('source_url'):
                surl = app['source_url']
                try:
                    if surl.endswith('/'):
                        sreq = urllib.request.Request(surl, headers={'User-Agent': 'solanum-catalog-check',
                                                                     'Accept': 'application/json'})
                        with urllib.request.urlopen(sreq, timeout=30) as sres:
                            if not sres.geturl().startswith('https://'):
                                fail(f'{app["id"]}: source_url redirected off HTTPS')
                            payload = json.loads(sres.read().decode('utf-8', 'replace'))
                            if not payload.get('files'):
                                fail(f'{app["id"]}: source_url index {surl} lists no Corresponding Source files')
                    else:
                        sreq = urllib.request.Request(surl, method='HEAD',
                                                      headers={'User-Agent': 'solanum-catalog-check'})
                        with urllib.request.urlopen(sreq, timeout=30) as sres:
                            if not sres.geturl().startswith('https://'):
                                fail(f'{app["id"]}: source_url redirected off HTTPS')
                            slen = parse_content_length(sres.headers)
                            if slen is not None and slen <= 0:
                                fail(f'{app["id"]}: source_url {surl} is empty')
                except (urllib.error.URLError, json.JSONDecodeError, ValueError) as error:
                    fail(f'{app["id"]}: source_url check failed for {surl}: {error}')
            print(f'{app["id"]}: {tag} {asset}, checked against nightly-store (Solanum Exclusive)')
            continue
        release = newest_release(app)
        tag = release['tag_name']
        asset = pattern_name(app['asset'], tag)
        files = {a['name']: a for a in release['assets'] if a.get('state', 'uploaded') == 'uploaded'}
        if not asset or asset not in files:
            fail(f'{app["id"]}: {tag} has no {asset or app["asset"]}')
        digest = files[asset].get('digest') or ''
        digest = digest[7:] if digest.startswith('sha256:') else ''
        pinned = app.get('release', {})
        how = []
        if pinned.get('tag') == tag:
            if files[asset]['size'] != pinned['size'] or (digest and digest != pinned['sha256']):
                fail(f'{app["id"]}: {tag}/{asset} is not the file the catalog pinned: it was replaced')
            how.append('pinned')
        if digest:
            how.append('GitHub\'s digest')
        if app['checksums'] in files:
            sums = urllib.request.urlopen(files[app['checksums']]['browser_download_url'], timeout=30).read()
            sums = sums.decode('utf-8', 'replace')
            if re.search(rf'^[0-9a-fA-F]{{64}}\s+\*?{re.escape(asset)}\s*$', sums, re.M):
                how.append(app['checksums'])
        if not how:
            warnings.append(f'{app["id"]}: {tag} has no checksum and isn\'t pinned yet; Solanum offers '
                            f'{pinned.get("tag", "nothing")} until the pin workflow pins it')
            print(f'WARNING {warnings[-1]}')
            continue
        print(f'{app["id"]}: {tag} {asset}, checked against {", ".join(how)}')


def main():
    catalog = json.loads((ROOT / 'catalog.json').read_text(encoding='utf-8'))
    apps = check_offline(catalog)
    pinned = sum(1 for app in apps if 'release' in app)
    icons = sum(1 for app in apps if 'icon' in app)
    print(f'catalog: {len(apps)} apps ({pinned} pinned, {icons} with an icon), {len(catalog.get("tips", []))} tips, '
          f'{len(catalog.get("eggs", []))} hidden')
    if '--online' in sys.argv[1:]:
        check_online(apps)
    print(f'PASS{f" ({len(warnings)} warnings)" if warnings else ""}')


if __name__ == '__main__':
    main()
