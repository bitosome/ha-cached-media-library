"""Metadata-only Stremio availability index for AIOStreams.

Publishes catalogues and search results containing only titles whose stream was
recently verified as playable under the family profile's own filters. It reads
AIOStreams through the public Stremio endpoint only: it never changes AIOStreams
configuration, never stores stream URLs, and never proxies video.
"""
import base64
import copy
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import sqlite3
import threading
import time
import unicodedata
import zlib
from collections import deque
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.parse import parse_qs, quote, unquote, urlsplit
from urllib.request import Request, urlopen

from tmdb_discovery import TMDBDiscovery
from tmdb_metadata import TMDBClient, TMDBError, TMDBMetadata, TMDBNotFound
from search_matching import search_score

# Include new/unknown settings conservatively. An allow-list of a few filters
# missed language, resolution, size and provider changes and kept stale verdicts.
# Only known presentation, identity and catalogue-only settings are excluded.
NON_POLICY_KEYS = frozenset({
    'uuid', 'encryptedPassword', 'accessKey', 'ip', 'showChanges',
    'manifestNotice', 'linkedAccounts', 'appliedTemplates',
    'addonName', 'addonLogo', 'addonBackground', 'addonDescription',
    'addonCategoryColors', 'formatter', 'sortCriteria', 'statistics',
    'hideErrors', 'hideErrorsForResources', 'catalogModifications',
    'newCatalogsDisabled', 'upstreamCatalogOrder', 'mergedCatalogs',
    'jellyfin', 'rpdbApiKey', 'topPosterApiKey', 'aioratingsApiKey',
    'aioratingsProfileId', 'openposterdbApiKey', 'openposterdbUrl',
    'openposterdbParameters', 'posterService', 'usePosterRedirectApi',
    'usePosterServiceForMeta',
})
# Settings that only order the accepted streams. Whether any cached stream is
# accepted does not depend on them, so changing them keeps confirmations,
# unless a filtering expression reads the order or the scores they produce.
ORDERING_KEYS = frozenset({
    'preferredResolutions', 'preferredQualities', 'preferredLanguages',
    'preferredSubtitles', 'preferredVisualTags', 'preferredAudioTags',
    'preferredAudioChannels', 'preferredStreamTypes', 'preferredEncodes',
    'preferredRegexPatterns', 'preferredReleaseGroups', 'preferredKeywords',
    'preferredStreamExpressions', 'rankedStreamExpressions', 'rankedRegexPatterns',
})
FILTER_EXPRESSION_KEYS = ('requiredStreamExpressions', 'excludedStreamExpressions', 'includedStreamExpressions')
ORDER_DEPENDENT = re.compile(r'\b(?:seScore|streamExpressionScore|regexScore|seMatched|seMatchedInRange|'
                             r'rseMatched|regexMatched|regexMatchedInRange|slice|pin|perGroup)\s*\(')
STRICT_FILTER = "cached(service(streams, 'torbox'))"
APP_VERSION = '0.12.0'  # Keep in sync with config.yaml; clients read it for caching.


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def folded(value):
    return unicodedata.normalize('NFKC', value).casefold().replace('ё', 'е')


def error_meta(meta):
    """AIOStreams answers a failed metadata provider with a placeholder card
    (name "[❌] <provider>"). It is a transport error, never a title's metadata."""
    if not isinstance(meta, dict):
        return False
    name = meta.get('name')
    return isinstance(name, str) and name.lstrip().startswith('[\u274c]')


def renumbered(existing, offered):
    """True when an offered episode list numbers a show differently from its
    existing checks. Stream providers address episodes by IMDb-style season and
    episode; TMDB lays some shows (mostly long anime) out in other seasons or
    with absolute numbers. Accepting such a list would delete confirmations and
    check episodes under identities the providers do not use. A few removed
    episodes, and any change to specials (season 0), remain an ordinary update."""
    if len(existing) < 4:
        return False
    if not existing & offered:
        return True
    regular = {i for i in existing if not re.search(r':0:\d+$', i)}
    missing = len(regular - offered)
    return len(regular) >= 4 and missing > max(3, len(regular) // 10)


def playable(stream):
    # AIOStreams can give information videos HTTP URLs, so a URL alone is not
    # enough. Its structured streamData identifies these independently of labels.
    if not isinstance(stream, dict) or stream.get('error'):
        return False
    data = stream.get('streamData') or {}
    if not isinstance(data, dict) or data.get('error'):
        return False
    if (data.get('type') or stream.get('type')) in ('info', 'info-basic', 'error', 'statistic', 'external', 'p2p', 'youtube'):
        return False
    if any(str(value).startswith(('aiostreamserror.', 'error.'))
           for value in (stream.get('id', ''), data.get('id', ''))):
        return False
    service = data.get('service')
    if isinstance(service, dict) and service.get('cached') is False:
        return False
    url = stream.get('url')
    if not isinstance(url, str):
        return False
    try:
        parsed = urlsplit(url)
        return (parsed.scheme in ('http', 'https') and bool(parsed.netloc)
                and 'aiostreamserror.' not in unquote(parsed.path))
    except ValueError:
        return False


def stream_verdict(result):
    if not isinstance(result, dict):
        return 'error', 0
    streams = result.get('streams')
    if not isinstance(streams, list):
        return 'error', 0
    count = sum(playable(s) for s in streams)
    if count:
        return 'available', count
    cards = [s for s in streams if isinstance(s, dict)]
    notices = ' '.join(str(s.get('description', '')) + ' ' + str(s.get('name', '')) for s in cards)
    structured_error = any(s.get('error') or (isinstance(s.get('streamData'), dict)
                           and (s['streamData'].get('error') or s['streamData'].get('type') == 'error'))
                           for s in cards)
    if (result.get('error') or result.get('errors') or structured_error
            or re.search(r'timeout|timed out|rate.?limit|unavailable|failed|error|429', notices, re.I)):
        return 'error', 0
    # hideErrors in the family profile can turn provider failures into streams:[].
    # Only an explicit filtering report proves absence; ambiguous empty responses
    # must retry without replacing or extending an earlier positive confirmation.
    filtered = any('removal reasons' in str(s.get('name', '')).casefold()
                   and re.search(r'\b(?:excluded|required|included|filtered)\b[^\n]*\([1-9]\d*\)',
                                 str(s.get('description', '')), re.I)
                   for s in cards)
    return ('unavailable' if filtered else 'error'), 0


def aired(video, now):
    if not video.get('id') or not isinstance(video.get('season'), int) or not isinstance(video.get('episode'), int):
        return False
    if video['season'] < 0 or video['episode'] < 1:
        return False
    released = video.get('released')
    if not released:  # Unknown air dates must not expose future episodes.
        return False
    try:
        dt = datetime.fromisoformat(released.replace('Z', '+00:00'))
        # Offsets are real time, not decoration: convert aware timestamps, only
        # naive ones (TMDB's midnight UTC dates) are assumed to be UTC.
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).timestamp() <= now
    except (ValueError, TypeError):
        return False


def recency(kind, preview, meta, now):
    """Sort key for newest-first shelves: a series' latest aired regular episode
    (so a new season of an older show counts as new), a movie's release date;
    else the newest year in the display metadata. '' sorts last."""
    if kind == 'series':
        videos = [v for v in meta.get('videos') or [] if isinstance(v, dict) and aired(v, now)]
        regular = [v for v in videos if v['season'] > 0] or videos
        dates = [v['released'][:10] for v in regular if isinstance(v.get('released'), str)]
        if dates:
            return max(dates)
    for document in (meta, preview):
        released = document.get('released')
        if isinstance(released, str) and re.match(r'\d{4}-\d{2}-\d{2}', released):
            return released[:10]
    for document in (preview, meta):
        years = re.findall(r'(?<!\d)(\d{4})(?!\d)', str(document.get('releaseInfo') or document.get('year') or ''))
        if years:
            return max(years) + '-00-00'
    return ''


# A parked check keeps a still-valid confirmation visible until it expires, but
# is never scheduled again (see Store._reconcile_series_checks).
PARKED_DUE = 1e15


def series_probes(videos):
    """The episodes that decide whether a series is shown, in probe order.

    Availability is decided per title, not per episode: the newest aired
    season's first episode, then the first season's first episode as a
    fallback. Debrid caches hold whole torrents, usually season packs, so one
    cached opener stands for its season; the details page lists every aired
    episode and the playback profile decides on each one when it is played.
    Specials are probed only when a show has nothing else."""
    regular = [v for v in videos if v['season'] > 0]
    pool = regular or videos
    if not pool:
        return []
    def opener(season):
        return min((v for v in pool if v['season'] == season), key=lambda v: (v['episode'], v['id']))['id']
    seasons = {v['season'] for v in pool}
    return list(dict.fromkeys((opener(max(seasons)), opener(min(seasons)))))


def ordering_affects_acceptance(config):
    for key in FILTER_EXPRESSION_KEYS:
        for item in config.get(key) or []:
            text = item.get('expression', '') if isinstance(item, dict) else item
            if not isinstance(text, str) or ORDER_DEPENDENT.search(text):
                return True
    return False


def policy_fingerprint(config, legacy=False):
    """Hash of the settings that decide whether a stream is accepted.

    `legacy` reproduces the scheme before 0.12.1, which also hashed ordering
    settings; a stored legacy hash of the same policy is adopted, not reset."""
    excluded = NON_POLICY_KEYS if legacy or ordering_affects_acceptance(config) else NON_POLICY_KEYS | ORDERING_KEYS
    policy = {k: copy.deepcopy(v) for k, v in config.items() if k not in excluded}
    presets = []
    for preset in policy.pop('presets', []) or []:
        if not isinstance(preset, dict):
            presets.append(preset)  # Malformed/unknown settings still change policy.
            continue
        if preset.get('enabled') is False:
            continue
        options = preset.get('options') or {}
        resources = options.get('resources') if isinstance(options, dict) else None
        if isinstance(resources, list) and resources:
            names = [r.get('name') if isinstance(r, dict) else r for r in resources]
            if all(name in ('catalog', 'meta', 'subtitles', 'addon_catalog', 'watch_state') for name in names):
                continue
        item = {k: v for k, v in preset.items() if k != 'category'}
        if isinstance(resources, list) and 'stream' in [r.get('name') if isinstance(r, dict) else r for r in resources]:
            # Toggling catalogue or metadata output on a stream provider doesn't
            # change the stream policy, but retain stream-specific resource data.
            item['options']['resources'] = [r for r in resources if (r.get('name') if isinstance(r, dict) else r) == 'stream']
        presets.append(item)
    if presets:
        policy['presets'] = presets
    for key in ('variants', 'healthChecks'):
        if isinstance(policy.get(key), list):
            policy[key] = [{k: v for k, v in item.items() if k != 'name'} if isinstance(item, dict) else item
                           for item in policy[key]]
    parent = policy.get('parentConfig')
    if isinstance(parent, dict) and isinstance(parent.get('mergeStrategies'), dict):
        strategies = parent['mergeStrategies']
        for key in ('sorting', 'formatter', 'branding'):
            strategies.pop(key, None)
        if isinstance(strategies.get('fieldOverrides'), dict):
            strategies['fieldOverrides'] = {k: v for k, v in strategies['fieldOverrides'].items() if k not in NON_POLICY_KEYS}
    return hashlib.sha256(encode(policy).encode()).hexdigest()


def is_scanner_catalog(catalog_id, instance_id):
    """True for catalogues this add-on publishes, so we never index ourselves."""
    if catalog_id.startswith(instance_id):
        return True
    suffix = catalog_id.split('.', 1)[1] if '.' in catalog_id else catalog_id
    return suffix.startswith('cached-')


class Store:
    def __init__(self, path, positive=43200, negative=86400, max_episodes=12, catalog_refresh=21600):
        self.path, self.positive, self.negative, self.max_episodes = path, positive, negative, max_episodes
        self.catalog_refresh = catalog_refresh
        self.lock = threading.RLock()
        self.identity_conflicts = set()
        self._genres_cache = {}
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript('''
          PRAGMA journal_mode=WAL;
          CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY,value TEXT);
          CREATE TABLE IF NOT EXISTS categories (id TEXT PRIMARY KEY,type TEXT,name TEXT,upstream TEXT,position INTEGER,extra TEXT,active INTEGER DEFAULT 1,offset INTEGER DEFAULT 0,done INTEGER DEFAULT 0,refresh REAL DEFAULT 0,generation REAL DEFAULT 0);
          CREATE TABLE IF NOT EXISTS titles (type TEXT,id TEXT,preview TEXT,meta TEXT,search TEXT,meta_due REAL DEFAULT 0,meta_checked REAL DEFAULT 0,priority INTEGER DEFAULT 9999,rank INTEGER DEFAULT 999999,meta_claimed REAL DEFAULT 0,PRIMARY KEY(type,id));
          CREATE TABLE IF NOT EXISTS membership (category TEXT,type TEXT,id TEXT,rank INTEGER,seen REAL DEFAULT 0,PRIMARY KEY(category,type,id));
          CREATE TABLE IF NOT EXISTS checks (type TEXT,id TEXT,parent TEXT,status TEXT DEFAULT 'pending',checked REAL DEFAULT 0,expires REAL DEFAULT 0,due REAL DEFAULT 0,attempted REAL DEFAULT 0,failures INTEGER DEFAULT 0,count INTEGER DEFAULT 0,priority INTEGER DEFAULT 0,PRIMARY KEY(type,id,parent));
          CREATE TABLE IF NOT EXISTS tmdb_ids (kind TEXT,tmdb_id INTEGER,imdb_id TEXT,expires REAL NOT NULL,PRIMARY KEY(kind,tmdb_id));
          CREATE INDEX IF NOT EXISTS due_checks ON checks(due,priority);
          CREATE INDEX IF NOT EXISTS parent_checks ON checks(type,parent,status,expires);
          CREATE INDEX IF NOT EXISTS title_memberships ON membership(type,id);
        ''')
        self.migrate()
        self.db.commit()

    def migrate(self):
        """Add columns introduced after a database was first created."""
        wanted = {'titles': [('priority', 'INTEGER DEFAULT 9999'), ('rank', 'INTEGER DEFAULT 999999'),
                             ('meta_claimed', 'REAL DEFAULT 0'), ('scan_touched', 'REAL DEFAULT 0')],
                  'categories': [('active', 'INTEGER DEFAULT 1'), ('search_only', 'INTEGER NOT NULL DEFAULT 0')]}
        added = set()
        for table, columns in wanted.items():
            existing = {row[1] for row in self.db.execute('PRAGMA table_info(%s)' % table)}
            for name, ddl in columns:
                if name not in existing:
                    self.db.execute('ALTER TABLE %s ADD COLUMN %s %s' % (table, name, ddl))
                    added.add(name)
        if 'rank' in added:
            # Ranks are recorded while crawling, so re-crawl once to populate them.
            # Verified results survive: checks are only inserted, never reset here.
            self.db.execute('UPDATE categories SET done=0,refresh=0,offset=0')
        columns = {row[1]: row[5] for row in self.db.execute('PRAGMA table_info(checks)')}
        if 'parent' in columns and [k for k, v in columns.items() if v] == ['type', 'id']:
            # A title can be indexed under two identifiers (for example tmdb: and tt)
            # that resolve to the same episodes. Keyed by (type,id) only, the second
            # title's checks were silently discarded, so it could never be verified.
            self.db.executescript('''
              DROP INDEX IF EXISTS due_checks;
              DROP INDEX IF EXISTS parent_checks;
              ALTER TABLE checks RENAME TO checks_old;
              CREATE TABLE checks (type TEXT,id TEXT,parent TEXT,status TEXT DEFAULT 'pending',checked REAL DEFAULT 0,expires REAL DEFAULT 0,due REAL DEFAULT 0,attempted REAL DEFAULT 0,failures INTEGER DEFAULT 0,count INTEGER DEFAULT 0,priority INTEGER DEFAULT 0,PRIMARY KEY(type,id,parent));
              INSERT OR IGNORE INTO checks(type,id,parent,status,checked,expires,due,attempted,failures,count,priority)
                SELECT type,id,parent,status,checked,expires,due,attempted,failures,count,priority FROM checks_old;
              DROP TABLE checks_old;
              CREATE INDEX IF NOT EXISTS due_checks ON checks(due,priority);
              CREATE INDEX IF NOT EXISTS parent_checks ON checks(type,parent,status,expires);
            ''')
            # Re-queue so episodes whose checks were discarded are picked up again.
            self.db.execute("UPDATE titles SET meta_due=0,meta_checked=0 WHERE type='series'")
        # Repair series that were recorded as fetched but produced no episode checks,
        # which older versions could cache for a day (see the empty-list guard).
        self.db.execute('''UPDATE titles SET meta_due=0,meta_checked=0 WHERE type='series' AND meta_checked>0
          AND NOT EXISTS (SELECT 1 FROM checks c WHERE c.type='series' AND c.parent=titles.id)''')
        self.db.execute('CREATE INDEX IF NOT EXISTS checks_parent_due ON checks(type,parent,due,priority)')
        self.db.execute('CREATE INDEX IF NOT EXISTS checks_due_status ON checks(status,due)')
        version = self.db.execute("SELECT value FROM settings WHERE key='store_schema_version'").fetchone()
        if version is None or int(json.loads(version[0])) < 2:
            # Earlier releases fetched the published (filtered) episode list and
            # permanently truncated candidate checks. Fetch original metadata once
            # after upgrading, retaining all availability confirmations meanwhile.
            self.db.execute("UPDATE titles SET meta_due=0,meta_checked=0,meta_claimed=0 WHERE type='series'")
            self.db.execute("INSERT OR REPLACE INTO settings VALUES ('store_schema_version','2')")

    @staticmethod
    def search_names(*documents):
        """Keep translated/original names searchable when previews are refreshed."""
        names = set()
        fields = ('name', 'title', 'originalName', 'originalTitle', 'original_name',
                  'original_title', 'alternativeTitles', 'alternative_titles', 'aliases', 'titles')

        def collect(value):
            if isinstance(value, str) and value.strip():
                names.add(folded(value.strip()))
            elif isinstance(value, list):
                for item in value:
                    collect(item)
            elif isinstance(value, dict):
                for key in fields:
                    if key in value:
                        collect(value[key])

        for document in documents:
            collect(document)
        return '\n'.join(sorted(names))

    def _prune_search_results(self, now):
        """Hidden memberships use seen as expiry and rank as last search time."""
        removed = 0
        for category in self.db.execute('SELECT id,type FROM categories WHERE search_only=1').fetchall():
            expired = {row[0] for row in self.db.execute('SELECT id FROM membership WHERE category=? AND seen<=?',
                                                       (category['id'], now))}
            cap = self.setting('search_pool_cap_' + category['type']) or 1000
            evicted = {row[0] for row in self.db.execute('''SELECT id FROM membership WHERE category=? AND seen>?
              ORDER BY rank DESC,id LIMIT -1 OFFSET ?''', (category['id'], now, cap))}
            if expired or evicted:
                removed += self.db.executemany('DELETE FROM membership WHERE category=? AND id=?',
                                               [(category['id'], ident) for ident in expired | evicted]).rowcount
        if removed:
            # Evidence belonging to any ordinary shelf survives search eviction.
            self.db.execute('''DELETE FROM checks WHERE NOT EXISTS
              (SELECT 1 FROM membership m WHERE m.type=checks.type AND m.id=checks.parent)''')
            self.db.execute('''DELETE FROM titles WHERE NOT EXISTS
              (SELECT 1 FROM membership m WHERE m.type=titles.type AND m.id=titles.id)''')
        return removed

    def prune_search_results(self, now=None):
        with self.lock:
            existing_transaction = self.db.in_transaction
            removed = self._prune_search_results(time.time() if now is None else now)
            if removed and not existing_transaction:
                self.db.commit()
            return removed

    def add_search_results(self, kind, previews, now, ttl=604800, cap=1000):
        """Retain bounded discovery candidates without inventing availability.

        The pool is independent of visible shelves and never gets crawled. Caller
        queries are deliberately absent: only provider title aliases are indexed.
        """
        if (kind not in ('movie', 'series') or not isinstance(previews, list)
                or isinstance(cap, bool) or not isinstance(cap, int) or not 1 <= cap <= 5000
                or isinstance(ttl, bool) or not isinstance(ttl, (int, float))
                or not math.isfinite(ttl) or not 60 <= ttl <= 2592000
                or isinstance(now, bool) or not isinstance(now, (int, float))
                or not math.isfinite(now) or now <= 0):
            raise ValueError('Invalid search candidate pool')
        prepared = []
        fields = {'name', 'title', 'originalName', 'originalTitle', 'original_name', 'original_title',
                  'alternativeTitles', 'alternative_titles', 'aliases', 'titles', 'poster', 'posterShape',
                  'background', 'description', 'genres', 'releaseInfo', 'imdb_id', 'imdbId', 'tmdbId'}
        for preview in previews[:cap]:
            if (not isinstance(preview, dict) or not isinstance(preview.get('id'), str)
                    or not re.fullmatch(r'(?:tt\d+|tmdb:[1-9]\d*)', preview['id'])
                    or preview.get('type', kind) != kind
                    or not isinstance(preview.get('name'), str) or not preview['name'].strip()
                    or len(preview['name']) > 512):
                raise ValueError('Invalid search candidate')
            item = {key: copy.deepcopy(value) for key, value in preview.items() if key in fields}
            item.update(id=preview['id'], type=kind)
            if len(encode(item)) > 65536:
                raise ValueError('Search candidate is too large')
            if not isinstance(item.get('genres', []), list):
                raise ValueError('Invalid search candidate genres')
            item['genres'] = [v for v in item.get('genres', []) if isinstance(v, str)]
            prepared.append(item)
        with self.lock:
            try:
                category = 'internal-search-' + kind
                self.db.execute('''INSERT INTO categories
                  (id,type,name,upstream,position,extra,active,done,search_only)
                  VALUES (?,?,?,?,100000,'[]',1,1,1) ON CONFLICT(id) DO UPDATE SET active=1,done=1''',
                  (category, kind, 'Search candidates', category))
                self.db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)',
                                ('search_pool_cap_' + kind, encode(cap)))
                for index, item in enumerate(prepared):
                    previous = self.db.execute('SELECT preview,meta,search FROM titles WHERE type=? AND id=?',
                                               (kind, item['id'])).fetchone()
                    names = self.search_names(item, json.loads(previous['meta'] or '{}') if previous else {},
                                              previous['search'].splitlines() if previous and previous['search'] else [])
                    # A Russian search alias must not rename existing English shelves.
                    self.db.execute('''INSERT INTO titles(type,id,preview,search,priority,rank)
                      VALUES (?,?,?,?,9999,?) ON CONFLICT(type,id) DO UPDATE SET search=excluded.search''',
                      (kind, item['id'], encode(item), names, index))
                    self.db.execute('''INSERT INTO membership VALUES (?,?,?,?,?)
                      ON CONFLICT(category,type,id) DO UPDATE SET rank=excluded.rank,seen=excluded.seen''',
                      (category, kind, item['id'], now, now + ttl))
                    if kind == 'movie':
                        self.db.execute('INSERT OR IGNORE INTO checks(type,id,parent,priority) VALUES (?,?,?,9999)',
                                        (kind, item['id'], item['id']))
                self._prune_search_results(now)
                retained = {row[0] for row in self.db.execute('SELECT id FROM membership WHERE category=?', (category,))}
                self.db.commit()
                return list(dict.fromkeys(item['id'] for item in prepared if item['id'] in retained))
            except Exception:
                self.db.rollback()
                raise

    def _search_rows(self, kind, query, now, verified=False):
        # Long series have megabytes of episode metadata. Match lightweight title
        # fields first; only selected candidates need their full documents loaded.
        eligibility = '''AND EXISTS(SELECT 1 FROM checks c WHERE c.type=t.type AND c.parent=t.id
          AND c.status='available' AND c.expires>?)''' if verified else ''
        args = (kind, now + 60) if verified else (kind,)
        rows = self.db.execute('''SELECT t.id,t.search,t.rank FROM titles t WHERE t.type=? AND EXISTS
          (SELECT 1 FROM membership m JOIN categories cat ON cat.id=m.category
           WHERE m.type=t.type AND m.id=t.id AND cat.active=1) ''' + eligibility, args).fetchall()
        ranked = []
        for row in rows:
            score = search_score(query, row['search'])
            if score is not None:
                ranked.append((score, row['rank'], row['id']))
        return [ident for _, _, ident in sorted(ranked)]

    def search_matches(self, kind, query, limit=20, now=None):
        """Rank known candidates, including pending ones, for worker priority."""
        now = time.time() if now is None else now
        with self.lock:
            self.prune_search_results(now)
            return self._search_rows(kind, query, now)[:max(0, limit)]

    def setting(self, key, value=None):
        with self.lock:
            if value is not None:
                self.db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', (key, encode(value)))
                self.db.commit()
                return value
            row = self.db.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
            return json.loads(row[0]) if row else None

    def invalidate(self):
        with self.lock:
            # A parked row only kept an old confirmation visible; with the
            # confirmations gone it must not become a pending check again.
            self.db.execute('DELETE FROM checks WHERE due>=?', (PARKED_DUE,))
            self.db.execute("UPDATE checks SET status='pending',expires=0,due=0,attempted=0")
            self.db.commit()

    @staticmethod
    def _tmdb_identity_key(kind, tmdb_id):
        if kind not in ('movie', 'series') or isinstance(tmdb_id, bool):
            raise ValueError('Invalid TMDB identity')
        if not isinstance(tmdb_id, (str, int)) or not re.fullmatch(r'[1-9]\d*', str(tmdb_id)):
            raise ValueError('Invalid TMDB identity')
        value = int(tmdb_id)
        if value > 9223372036854775807:
            raise ValueError('Invalid TMDB identity')
        return kind, value

    def get_tmdb_identity(self, kind, tmdb_id, now):
        """Return fresh cached identity, including an explicit absent IMDb id.

        None means a cache miss; a row with imdb_id=None means the TMDB API
        authoritatively reported no IMDb mapping. Availability policy is unrelated
        to these identifiers and invalidating stream evidence leaves them intact.
        """
        key = self._tmdb_identity_key(kind, tmdb_id)
        with self.lock:
            row = self.db.execute('SELECT * FROM tmdb_ids WHERE kind=? AND tmdb_id=? AND expires>?',
                                  (*key, now)).fetchone()
            return dict(row) if row else None

    def set_tmdb_identity(self, kind, tmdb_id, imdb_id, expires):
        key = self._tmdb_identity_key(kind, tmdb_id)
        if imdb_id is not None and (not isinstance(imdb_id, str) or not re.fullmatch(r'tt\d+', imdb_id)):
            raise ValueError('Invalid IMDb identity')
        if (isinstance(expires, bool) or not isinstance(expires, (int, float))
                or not math.isfinite(expires) or expires <= 0):
            raise ValueError('Invalid identity expiration')
        with self.lock:
            self.db.execute('''INSERT INTO tmdb_ids VALUES (?,?,?,?) ON CONFLICT(kind,tmdb_id)
              DO UPDATE SET imdb_id=excluded.imdb_id,expires=excluded.expires''', (*key, imdb_id, expires))
            self.db.commit()

    def seed_tmdb_identities(self, now, ttl=604800):
        """Seed explicit, unambiguous existing pairs once; never renew their age.

        Existing mappings (including authoritative missing ids) always win. Both
        conflicting documents within one title and conflicts across title aliases
        prevent seeding, so upstream resolution decides ambiguous cases.
        """
        with self.lock:
            if self.setting('tmdb_identity_seed_v1') is not None:
                return 0
            candidates = {}
            blocked = set()
            for row in self.db.execute('SELECT type,id,preview,meta FROM titles'):
                try:
                    documents = [json.loads(row['preview']), json.loads(row['meta'] or '{}')]
                    if not all(isinstance(d, dict) for d in documents):
                        continue
                    ids = set()
                    for value in [row['id']] + [d.get('id') for d in documents]:
                        if isinstance(value, str) and re.fullmatch(r'tmdb:[1-9]\d*', value):
                            ids.add(int(value.split(':', 1)[1]))
                    for document in documents:
                        values = [document.get('tmdbId'), document.get('tmdb_id')]
                        providers = document.get('providerIds') or document.get('ProviderIds') or {}
                        if isinstance(providers, dict):
                            values.extend(providers.get(k) for k in ('Tmdb', 'tmdb', 'TMDB'))
                        for value in values:
                            if value is not None:
                                ids.add(self._tmdb_identity_key(row['type'], value)[1])
                    imdb = self._explicit_imdb(documents[0], documents[1], row['id'])
                except (ValueError, TypeError, AttributeError):
                    continue
                keys = {(row['type'], ident) for ident in ids}
                if len(keys) != 1 or imdb is None:
                    blocked.update(keys)
                    continue
                key = next(iter(keys))
                candidates.setdefault(key, set()).add(imdb)
            added = 0
            for key, imdb_ids in candidates.items():
                if key not in blocked and len(imdb_ids) == 1:
                    cur = self.db.execute('INSERT OR IGNORE INTO tmdb_ids VALUES (?,?,?,?)',
                                          (*key, next(iter(imdb_ids)), now + ttl))
                    added += cur.rowcount
            self.db.execute("INSERT OR REPLACE INTO settings VALUES ('tmdb_identity_seed_v1',?)", (encode(now),))
            self.db.commit()
            return added

    def add_categories(self, catalogs, instance_id):
        """Reconcile the published shelves with the catalogue source. The source is a
        dedicated profile that is never switched over, so its manifest is authoritative:
        shelves it no longer offers are retired rather than left stale."""
        with self.lock:
            retained = set()
            for position, cat in enumerate(catalogs):
                if cat.get('type') not in ('movie', 'series'):
                    continue
                if any(e.get('name') == 'search' and e.get('isRequired') for e in cat.get('extra', [])):
                    continue
                if is_scanner_catalog(cat['id'], instance_id):
                    continue
                cid = 'cached-' + hashlib.sha256((cat['type'] + '/' + cat['id']).encode()).hexdigest()[:16]
                retained.add(cid)
                self.db.execute(
                    '''INSERT INTO categories(id,type,name,upstream,position,extra,active) VALUES (?,?,?,?,?,?,1)
                       ON CONFLICT(id) DO UPDATE SET name=excluded.name,position=excluded.position,
                       extra=excluded.extra,
                       offset=CASE WHEN categories.active=0 THEN 0 ELSE categories.offset END,
                       done=CASE WHEN categories.active=0 THEN 0 ELSE categories.done END,
                       refresh=CASE WHEN categories.active=0 THEN 0 ELSE categories.refresh END,
                       generation=CASE WHEN categories.active=0 THEN categories.generation+1 ELSE categories.generation END,
                       active=1''',
                    (cid, cat['type'], cat.get('name', cat['id']), cat['id'], position, encode(cat.get('extra', []))))
            for row in self.db.execute('SELECT id FROM categories WHERE active=1 AND search_only=0').fetchall():
                if row['id'] not in retained:
                    self.db.execute('UPDATE categories SET active=0,generation=generation+1 WHERE id=?', (row['id'],))
            retired = [row[0] for row in self.db.execute('SELECT id FROM categories WHERE active=0').fetchall()]
            if retired:
                marks = ','.join('?' for _ in retired)
                self.db.execute('DELETE FROM membership WHERE category IN (%s)' % marks, retired)
                # Titles and checks that no longer belong to any shelf are dropped.
                self.db.execute('DELETE FROM checks WHERE NOT EXISTS (SELECT 1 FROM membership m WHERE m.type=checks.type AND m.id=checks.parent)')
                self.db.execute('DELETE FROM titles WHERE NOT EXISTS (SELECT 1 FROM membership m WHERE m.type=titles.type AND m.id=titles.id)')
            self.db.commit()

    def configure_crawl(self, cap, refresh_hours, revision=''):
        """Apply crawl settings once without discarding membership or evidence.

        Old databases have no recorded depth: re-crawl their active shelves once.
        A depth change starts a new generation for paginated shelves, including
        those previously marked complete, instead of waiting for tomorrow. A
        manually changed source revision refreshes every active shelf, including
        curated catalogues, without invalidating stream confirmations.
        """
        settings = {'max_candidates': cap, 'refresh_hours': refresh_hours, 'revision': revision or ''}
        with self.lock:
            previous = self.setting('crawl_settings')
            self.catalog_refresh = refresh_hours * 3600
            if isinstance(previous, dict) and 'revision' not in previous:
                # Upgrading without explicitly setting a revision must not start
                # a second migration crawl on an otherwise configured index.
                previous = dict(previous, revision='')
            if previous == settings:
                return 0
            legacy = not isinstance(previous, dict) or 'max_candidates' not in previous
            depth_changed = legacy or previous['max_candidates'] != cap
            revision_changed = not legacy and previous['revision'] != settings['revision']
            restarted = 0
            for cat in self.db.execute('SELECT * FROM categories WHERE active=1 AND search_only=0').fetchall():
                paginated = any(e.get('name') == 'skip' for e in json.loads(cat['extra']))
                if legacy or revision_changed or (depth_changed and paginated):
                    self.db.execute('''UPDATE categories SET offset=0,done=0,refresh=0,
                      generation=generation+1 WHERE id=?''', (cat['id'],))
                    restarted += 1
                elif cat['done'] and cat['refresh'] > 0:
                    old_hours = previous.get('refresh_hours', 24)
                    if old_hours > refresh_hours:
                        # refresh is the previous completion time plus its old
                        # interval. A shorter interval may already be overdue.
                        # Never postpone an existing deadline when lengthening
                        # the interval: it may instead be a short provider retry.
                        # The next successful crawl adopts the longer interval.
                        deadline = cat['refresh'] + (refresh_hours - old_hours) * 3600
                        self.db.execute('UPDATE categories SET refresh=? WHERE id=?',
                                        (max(0, deadline), cat['id']))
            self.db.execute("INSERT OR REPLACE INTO settings VALUES ('crawl_settings',?)", (encode(settings),))
            self.db.commit()
            return restarted

    def add_page(self, cat, previews, offset, cap, complete=False, next_offset=None):
        """Apply a page, optionally with authoritative completion/raw cursor.

        Native discovery validates the source response before setting complete or
        providing next_offset. That cursor counts source candidates, even when
        local filtering leaves fewer previews. Legacy Stremio empty responses
        remain ambiguous and cannot retire unseen membership.
        """
        if (isinstance(offset, bool) or not isinstance(offset, int) or offset < 0
                or isinstance(cap, bool) or not isinstance(cap, int) or cap < 1 or offset > cap
                or not isinstance(complete, bool) or not isinstance(previews, list)):
            raise ValueError('Invalid catalogue pagination')
        explicit_cursor = next_offset is not None
        if explicit_cursor and (isinstance(next_offset, bool) or not isinstance(next_offset, int)
                                or next_offset < offset + len(previews)
                                or (next_offset <= offset and not complete and offset < cap)):
            raise ValueError('Invalid catalogue cursor')
        cursor = min(cap, next_offset if explicit_cursor else offset + len(previews))
        with self.lock:
            current = self.db.execute('SELECT active,generation,offset,done FROM categories WHERE id=?', (cat['id'],)).fetchone()
            if current is None or not current['active'] or current['generation'] != cat['generation']:
                # A response may arrive after the category was removed/restored or
                # after another crawl started. It must not revive obsolete members.
                return False
            if (explicit_cursor or complete) and offset != (0 if current['done'] else current['offset']):
                return False
            remaining = max(0, cap - offset)
            if remaining == 0:
                # The configured depth is itself a complete stopping condition,
                # including a resumed crawl already at its boundary. No upstream
                # response is needed to retain only members within that boundary.
                self.db.execute('DELETE FROM membership WHERE category=? AND (seen!=? OR rank>=?)',
                                (cat['id'], current['generation'], cap))
                self.db.execute('UPDATE categories SET offset=?,done=1,refresh=? WHERE id=?',
                                (cap, time.time() + self.catalog_refresh, cat['id']))
                self.db.commit()
                return True
            # Providers may return full pages beyond our configured boundary.
            # Preserve their skip progression on earlier pages; trim only the
            # final page so a depth of 25 does not silently become 40.
            previews = previews[:remaining]
            if any(not isinstance(p, dict) or not isinstance(p.get('id'), str) or not p['id'] for p in previews):
                raise ValueError('Invalid catalogue preview')
            if not previews and not complete and not explicit_cursor:
                # AIOStreams can return an empty list after a provider failure.
                # Never use that alone to remove previously indexed membership.
                # An empty end page is safe to finish when every old member was
                # already seen in the current crawl; otherwise retry from page 1.
                unseen = self.db.execute('''SELECT 1 FROM membership WHERE category=?
                  AND (?=0 OR seen!=?) LIMIT 1''', (cat['id'], offset, current['generation'])).fetchone()
                retry = unseen is not None
                refresh = time.time() + (600 if retry or offset == 0 else self.catalog_refresh)
                self.db.execute('UPDATE categories SET offset=?,done=1,refresh=? WHERE id=?',
                                (offset, refresh, cat['id']))
                self.db.commit()
                return True
            generation = max(time.time(), current['generation'] + 1) if offset == 0 else cat['generation']
            if offset == 0:
                self.db.execute('UPDATE categories SET generation=? WHERE id=?', (generation, cat['id']))
            new = 0
            for n, p in enumerate(previews):
                if not isinstance(p, dict) or not isinstance(p.get('id'), str):
                    continue
                kind, ident = cat['type'], p['id']
                p = {k: v for k, v in p.items() if k not in ('videos', 'streams')}
                p['type'] = kind
                # Breadth first: the first page of every shelf is indexed before the
                # second, and the curated family shelves come before everything else.
                shelf = -100 if 'familycurated' in cat['upstream'] else offset // 20
                previous = self.db.execute('SELECT meta,search FROM titles WHERE type=? AND id=?', (kind, ident)).fetchone()
                search = self.search_names(p, json.loads(previous['meta'] or '{}') if previous else {},
                                           previous['search'].splitlines() if previous and previous['search'] else [])
                self.db.execute('''INSERT INTO titles(type,id,preview,search,priority,rank) VALUES (?,?,?,?,?,?)
                  ON CONFLICT(type,id) DO UPDATE SET preview=excluded.preview,search=excluded.search,
                  priority=CASE WHEN titles.priority<excluded.priority THEN titles.priority ELSE excluded.priority END,
                  rank=CASE WHEN titles.rank<excluded.rank THEN titles.rank ELSE excluded.rank END''',
                  (kind, ident, encode(p), search, shelf, offset + n))
                seen = self.db.execute('SELECT seen FROM membership WHERE category=? AND type=? AND id=?', (cat['id'], kind, ident)).fetchone()
                new += int(seen is None or seen[0] != generation)
                self.db.execute('''INSERT INTO membership VALUES (?,?,?,?,?) ON CONFLICT(category,type,id)
                  DO UPDATE SET rank=excluded.rank,seen=excluded.seen''', (cat['id'], kind, ident, offset + n, generation))
                # Curated shelves are probed first, then page by page across the rest.
                if kind == 'movie':
                    self.db.execute('INSERT OR IGNORE INTO checks(type,id,parent,priority) VALUES (?,?,?,?)', (kind, ident, ident, shelf))
            skip = any(e.get('name') == 'skip' for e in json.loads(cat['extra']))
            done = complete or (not explicit_cursor and offset > 0 and not new) or not skip or cursor >= cap
            if done:
                self.db.execute('DELETE FROM membership WHERE category=? AND seen!=?', (cat['id'], generation))
            self.db.execute('UPDATE categories SET offset=?,done=?,refresh=? WHERE id=?',
                            (cursor, int(done), time.time() + self.catalog_refresh if done else 0, cat['id']))
            self.db.commit()
            return True

    def save_meta(self, kind, ident, meta, now, retry=1800, keep_identity=False):
        """Store fetched metadata. `keep_identity` (native metadata) refuses an
        episode list that shares no id with a show's existing checks, so a
        numbering mismatch cannot silently discard every confirmation."""
        with self.lock:
            title = self.db.execute('''SELECT * FROM titles t WHERE type=? AND id=? AND EXISTS
              (SELECT 1 FROM membership m JOIN categories c ON c.id=m.category
               WHERE m.type=t.type AND m.id=t.id AND c.active=1)''', (kind, ident)).fetchone()
            if title is None:
                return
            videos = []
            valid = (isinstance(meta, dict) and isinstance(meta.get('id'), str) and bool(meta['id'])
                     and not error_meta(meta))
            if valid and kind == 'series':
                listed = meta.get('videos')
                valid = isinstance(listed, list) and all(isinstance(v, dict) for v in listed)
                if valid:
                    videos = sorted((v for v in listed if isinstance(v.get('id'), str)
                                     and isinstance(v.get('released'), str) and aired(v, now)),
                                    key=lambda v: (v['season'] == 0, v['season'], v['episode'], v['id']))
                    valid = bool(videos)
                if valid and keep_identity:
                    # Compare with the episode list SenPlayer currently shows. Only a
                    # show's probe episodes have checks, too few to judge numbering.
                    existing = self._stored_episode_ids(title, now) or {r['id'] for r in self.db.execute(
                        'SELECT id FROM checks WHERE type=? AND parent=?', (kind, ident)).fetchall()}
                    if renumbered(existing, {v['id'] for v in videos}):
                        self.identity_conflicts.add((kind, ident))
                        valid = False
                        # The season layout will not change by itself; look again daily.
                        retry = max(retry, 86400)
            if not valid:
                # Empty/malformed metadata is not evidence that existing episodes
                # disappeared. Keep both previous metadata and check results.
                self.db.execute('UPDATE titles SET meta_due=?,meta_claimed=0 WHERE type=? AND id=?',
                                (now + retry, kind, ident))
                self.db.commit()
                return
            self.identity_conflicts.discard((kind, ident))
            meta = copy.deepcopy(meta)
            meta.pop('streams', None)
            # Retain translated names encountered in previous metadata responses.
            search = self.search_names(json.loads(title['preview']), meta,
                                       json.loads(title['meta'] or '{}'), (title['search'] or '').splitlines())
            self.db.execute('UPDATE titles SET meta=?,meta_due=?,meta_checked=?,meta_claimed=0,search=? WHERE type=? AND id=?',
                            (encode(meta), now + 86400, now, search, kind, ident))
            if kind == 'series':
                try:
                    self._reconcile_series_checks(ident, videos, now)
                except Exception:
                    self.db.rollback()
                    raise
            self.db.commit()

    @staticmethod
    def _stored_episode_ids(title, now):
        """Aired episode ids of a title's stored metadata (empty if none)."""
        try:
            stored = json.loads(title['meta'] or '{}')
        except ValueError:
            return set()
        if not isinstance(stored, dict) or error_meta(stored) or not isinstance(stored.get('videos'), list):
            return set()
        return {v['id'] for v in stored['videos'] if isinstance(v, dict) and isinstance(v.get('id'), str) and aired(v, now)}

    def _reconcile_series_checks(self, ident, videos, now):
        """Keep only a series' probe checks; caller holds lock and transaction.

        A confirmation of any other episode stays visible until it expires
        ("parked": never scheduled again) and is removed afterwards. Nothing is
        copied between episodes, so no confirmation is manufactured."""
        probes = series_probes(videos)
        for position, episode in enumerate(probes):
            self.db.execute('''INSERT INTO checks(type,id,parent,priority) VALUES ('series',?,?,?)
              ON CONFLICT(type,id,parent) DO UPDATE SET priority=excluded.priority,
              due=CASE WHEN checks.due>=? THEN 0 ELSE checks.due END''', (episode, ident, position, PARKED_DUE))
        keep = set(probes)
        for row in self.db.execute("SELECT id,status,expires FROM checks WHERE type='series' AND parent=?",
                                   (ident,)).fetchall():
            if row['id'] in keep:
                continue
            if row['status'] == 'available' and row['expires'] > now + 60:
                self.db.execute("UPDATE checks SET due=? WHERE type='series' AND id=? AND parent=?",
                                (PARKED_DUE, row['id'], ident))
            else:
                self.db.execute("DELETE FROM checks WHERE type='series' AND id=? AND parent=?", (row['id'], ident))
        if self.setting('policy'):
            self._share_alias_checks(keep, now)

    def adopt_title_level_checks(self, marker='title_level_checks_v1', now=None):
        """One-time move from per-episode checks to per-title probes, using the
        stored episode lists (no network). Shows without stored metadata are
        reconciled when their metadata is next fetched."""
        now = time.time() if now is None else now
        with self.lock:
            if self.setting(marker) is not None:
                return None
            before = self.db.execute("SELECT count(*) FROM checks WHERE type='series'").fetchone()[0]
            shows = 0
            try:
                for title in self.db.execute("SELECT id,meta FROM titles WHERE type='series' AND meta IS NOT NULL").fetchall():
                    try:
                        stored = json.loads(title['meta'])
                    except ValueError:
                        continue
                    if not isinstance(stored, dict) or error_meta(stored) or not isinstance(stored.get('videos'), list):
                        continue
                    videos = [v for v in stored['videos'] if isinstance(v, dict) and isinstance(v.get('id'), str)
                              and isinstance(v.get('released'), str) and aired(v, now)]
                    if videos:
                        self._reconcile_series_checks(title['id'], videos, now)
                        shows += 1
                after = self.db.execute("SELECT count(*) FROM checks WHERE type='series'").fetchone()[0]
                result = {'shows': shows, 'series_checks_before': before, 'series_checks_after': after}
                self.db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', (marker, encode(dict(result, at=now))))
                self.db.commit()
                return result
            except Exception:
                self.db.rollback()
                raise

    def tmdb_hint(self, kind, ident):
        """A TMDB id already recorded for this title, or None. Only a hint: the
        metadata adapter confirms it against the requested identity."""
        with self.lock:
            row = self.db.execute('SELECT preview,meta FROM titles WHERE type=? AND id=?', (kind, ident)).fetchone()
            if row is None:
                return None
            for raw in (row['preview'], row['meta']):
                try:
                    document = json.loads(raw or '{}')
                except ValueError:
                    continue
                if not isinstance(document, dict) or error_meta(document):
                    continue
                for field in ('tmdbId', 'tmdb_id'):
                    value = document.get(field)
                    if isinstance(value, (int, str)) and not isinstance(value, bool) and re.fullmatch(r'[1-9]\d{0,17}', str(value)):
                        return int(value)
            if re.fullmatch(r'tt\d+', ident):
                rows = self.db.execute('SELECT tmdb_id FROM tmdb_ids WHERE kind=? AND imdb_id=? LIMIT 2',
                                       (kind, ident)).fetchall()
                if len(rows) == 1:
                    return rows[0]['tmdb_id']
            return None

    def refresh_all_metadata(self, marker):
        """Queue one metadata refresh of every title, provider error cards first.
        Stored metadata and confirmations stay in place until replaced."""
        with self.lock:
            if self.setting(marker) is not None:
                return 0
            poisoned = 0
            # Series metadata can be megabytes; only parse rows carrying the marker.
            for row in self.db.execute("SELECT type,id,meta FROM titles WHERE instr(meta, '\u274c')>0 OR instr(meta, '\\u274c')>0").fetchall():
                try:
                    bad = error_meta(json.loads(row['meta']))
                except ValueError:
                    bad = True
                if bad:
                    self.db.execute('UPDATE titles SET meta=NULL,meta_checked=0 WHERE type=? AND id=?',
                                    (row['type'], row['id']))
                    poisoned += 1
            self.db.execute('UPDATE titles SET meta_due=0,meta_claimed=0')
            self.db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', (marker, encode(time.time())))
            self.db.commit()
            return poisoned

    @staticmethod
    def _explicit_imdb(preview, meta, parent):
        """Only an unambiguous IMDb identity can link two show aliases.

        Episode ids and human-readable titles alone do not establish a parent
        relationship: some providers reuse generic episode ids across shows.
        """
        identities = set()
        for value in (parent, preview.get('id'), meta.get('id')):
            if isinstance(value, str) and re.fullmatch(r'tt\d+', value):
                identities.add(value)
        for document in (preview, meta):
            for field in ('imdb_id', 'imdbId'):
                value = document.get(field)
                if isinstance(value, str) and re.fullmatch(r'tt\d+', value):
                    identities.add(value)
            providers = document.get('providerIds') or document.get('ProviderIds') or {}
            if isinstance(providers, dict):
                for field in ('Imdb', 'imdb', 'IMDB'):
                    value = providers.get(field)
                    if isinstance(value, str) and re.fullmatch(r'tt\d+', value):
                        identities.add(value)
        return next(iter(identities)) if len(identities) == 1 else None

    def _share_alias_checks(self, episode_ids, now):
        """Reconcile identical episode requests; caller holds lock/transaction.

        All conclusive rows belong to the stored policy: invalidation removes
        their verdicts before the policy changes. This never creates checks or
        manufactures a new timestamp/TTL, and never shares movie-id queries.
        """
        ids = list(set(episode_ids))
        identities = {}
        shared = 0
        for offset in range(0, len(ids), 250):
            batch = ids[offset:offset + 250]
            marks = ','.join('?' for _ in batch)
            rows = self.db.execute('''SELECT c.* FROM checks c WHERE c.type='series' AND c.id IN (%s)
              AND EXISTS(SELECT 1 FROM membership m JOIN categories cat ON cat.id=m.category
                WHERE m.type=c.type AND m.id=c.parent AND cat.active=1)''' % marks, batch).fetchall()
            by_episode = {}
            for row in rows:
                by_episode.setdefault(row['id'], []).append(row)
            for same_episode in by_episode.values():
                if len(same_episode) < 2:
                    continue
                by_identity = {}
                for row in same_episode:
                    parent = row['parent']
                    if parent not in identities:
                        title = self.db.execute("SELECT preview,meta FROM titles WHERE type='series' AND id=?", (parent,)).fetchone()
                        try:
                            preview = json.loads(title['preview']) if title else {}
                            meta = json.loads(title['meta'] or '{}') if title else {}
                            identities[parent] = self._explicit_imdb(preview, meta, parent)
                        except (ValueError, TypeError, AttributeError):
                            identities[parent] = None
                    canonical = identities[parent]
                    if canonical:
                        by_identity.setdefault(canonical, []).append(row)
                for aliases in by_identity.values():
                    if len(aliases) < 2:
                        continue
                    evidence = [r for r in aliases if r['status'] in ('available', 'unavailable')
                                and r['checked'] > 0]
                    if not evidence:
                        continue
                    # A newer negative must suppress an older positive. Tied
                    # contradictory verdicts are also resolved conservatively.
                    source = max(evidence, key=lambda r: (r['checked'], r['status'] == 'unavailable', -r['expires']))
                    ttl = self.positive if source['status'] == 'available' else self.negative
                    expiry = min(source['expires'], source['checked'] + ttl)
                    due = min(source['due'], expiry - 60)
                    for target in aliases:
                        if target['checked'] > source['checked']:
                            continue
                        proof = (source['status'], source['checked'], expiry, source['count'])
                        if (target['status'], target['checked'], target['expires'], target['count']) == proof:
                            continue
                        cur = self.db.execute('''UPDATE checks SET status=?,checked=?,expires=?,count=?,
                          due=CASE WHEN failures>0 THEN MAX(due,?) ELSE ? END
                          WHERE type='series' AND id=? AND parent=? AND checked<=?''',
                          (*proof, due, due, target['id'], target['parent'], source['checked']))
                        shared += cur.rowcount
        return shared

    def reconcile_alias_confirmations(self, policy, now=None):
        """Repair pre-existing split alias evidence once per verified policy."""
        now = time.time() if now is None else now
        with self.lock:
            if not policy or self.setting('policy') != policy:
                raise ValueError('Alias reconciliation requires the current playback policy')
            if self.setting('alias_reconciled_policy_v1') == policy:
                return {'shared': 0, 'already_reconciled': True}
            ids = [row[0] for row in self.db.execute('''SELECT DISTINCT c.id FROM checks c
              WHERE c.type='series' AND c.status IN ('available','unavailable') AND c.expires>?
              AND EXISTS(SELECT 1 FROM checks other WHERE other.type=c.type AND other.id=c.id AND other.parent!=c.parent)''',
              (now + 60,))]
            try:
                shared = self._share_alias_checks(ids, now)
                self.db.execute("INSERT OR REPLACE INTO settings VALUES ('alias_reconciled_policy_v1',?)", (encode(policy),))
                self.db.commit()
                return {'shared': shared, 'already_reconciled': False}
            except Exception:
                self.db.rollback()
                raise

    def record(self, kind, ident, parent, verdict, count, now):
        with self.lock:
            row = self.db.execute('''SELECT * FROM checks c WHERE type=? AND id=? AND parent=? AND EXISTS
              (SELECT 1 FROM membership m JOIN categories cat ON cat.id=m.category
               WHERE m.type=c.type AND m.id=c.parent AND cat.active=1)''', (kind, ident, parent)).fetchone()
            if row is None:
                return
            if verdict != 'error' and row['checked'] > now:
                return  # An out-of-order result cannot replace newer evidence.
            if verdict == 'error':
                failures = row['failures'] + 1
                # A failure never extends an earlier positive confirmation.
                self.db.execute('UPDATE checks SET due=?,attempted=?,failures=? WHERE type=? AND id=? AND parent=?',
                                (now + min(3600, 120 * 2 ** min(failures, 5)), now, failures, kind, ident, parent))
            else:
                ttl = self.positive if verdict == 'available' else self.negative
                self.db.execute('''UPDATE checks SET status=?,checked=?,expires=?,due=?,attempted=?,failures=0,count=?
                  WHERE type=? AND id=? AND parent=?''', (verdict, now, now + ttl, now + ttl * .8, now, count, kind, ident, parent))
                if kind == 'series' and verdict == 'available':
                    # One confirmed probe shows the series; its fallback probe waits
                    # until shortly after this one's renewal, and runs then only if
                    # the renewal has not confirmed the series again.
                    self.db.execute('''UPDATE checks SET due=MAX(due,?) WHERE type='series' AND parent=? AND id!=?
                      AND NOT (status='available' AND expires>?)''', (now + ttl * .8 + 600, parent, ident, now + 60))
                if kind == 'series' and self.setting('policy'):
                    try:
                        self._share_alias_checks([ident], now)
                    except Exception:
                        self.db.rollback()
                        raise
            self.db.commit()

    def recover_confirmations(self, snapshot, policy, digest, now=None):
        """Restore administrator-supplied evidence, never manufacture a new check.

        Only a policy-matched backup can repair pending rows. A newer conclusive
        result always wins; an error-only attempt must not erase earlier evidence.
        The original confirmation time and expiry are preserved (or shortened).
        """
        now = time.time() if now is None else now
        if not isinstance(snapshot, dict) or snapshot.get('version') != 1 or snapshot.get('policy') != policy:
            raise ValueError('Recovery snapshot does not match the current playback policy')
        records = snapshot.get('checks')
        if not isinstance(records, list) or len(records)>100000:
            raise ValueError('Invalid recovery snapshot record count')
        valid = []
        for item in records:
            if not isinstance(item,dict) or item.get('type') not in ('movie','series'):
                raise ValueError('Invalid recovery snapshot record')
            if not all(isinstance(item.get(k),str) and 0<len(item[k])<=512 for k in ('id','parent')):
                raise ValueError('Invalid recovery snapshot identifier')
            for k in ('checked','expires','due'):
                v=item.get(k)
                if isinstance(v,bool) or not isinstance(v,(int,float)) or not math.isfinite(v):
                    raise ValueError('Invalid recovery snapshot timestamp')
            if not 0<item['checked']<=now or item['expires']<=item['checked'] or item['due']<item['checked']:
                raise ValueError('Invalid recovery snapshot confirmation interval')
            if isinstance(item.get('count'),bool) or not isinstance(item.get('count'),int) or item['count']<1:
                raise ValueError('Invalid recovery snapshot stream count')
            expiry=min(item['expires'],item['checked']+self.positive)
            if expiry>now+60:
                valid.append((item,expiry))
        with self.lock:
            applied=self.setting('applied_recovery_snapshots') or []
            if digest in applied:
                return {'restored':0,'already_applied':True}
            restored=0
            try:
                for item,expiry in valid:
                    cur=self.db.execute('''UPDATE checks SET status='available',checked=?,expires=?,count=?,
                      due=CASE WHEN failures>0 THEN MAX(due,?) ELSE ? END
                      WHERE type=? AND id=? AND parent=? AND status='pending' AND checked<=?
                      AND EXISTS(SELECT 1 FROM membership m JOIN categories c ON c.id=m.category
                        WHERE m.type=checks.type AND m.id=checks.parent AND c.active=1)''',
                      (item['checked'],expiry,item['count'],min(item['due'],expiry-60),min(item['due'],expiry-60),
                       item['type'],item['id'],item['parent'],item['checked']))
                    restored+=cur.rowcount
                applied.append(digest)
                self.db.execute("INSERT OR REPLACE INTO settings VALUES ('applied_recovery_snapshots',?)",(encode(applied),))
                result={'restored':restored,'fresh_snapshot_records':len(valid),'applied_at':now}
                self.db.execute("INSERT OR REPLACE INTO settings VALUES ('last_recovery',?)",(encode(result),))
                self.db.commit()
                return result
            except Exception:
                self.db.rollback()
                raise

    def visible(self, kind, ident, now):
        self.prune_search_results(now)
        return self.db.execute('''SELECT 1 FROM checks c WHERE type=? AND parent=? AND status='available' AND expires>?
          AND EXISTS (SELECT 1 FROM membership m JOIN categories cat ON cat.id=m.category
            WHERE m.type=c.type AND m.id=c.parent AND cat.active=1) LIMIT 1''',
                               (kind, ident, now + 60)).fetchone() is not None

    @staticmethod
    def canonical_id(preview, meta):
        """Only merge aliases with an explicit shared identifier, never by title."""
        for document in (meta, preview):
            for field in ('imdb_id', 'imdbId'):
                ident = document.get(field)
                if isinstance(ident, str) and re.fullmatch(r'tt\d+', ident):
                    return ident
            providers = document.get('providerIds') or document.get('ProviderIds') or {}
            if isinstance(providers, dict):
                ident = providers.get('Imdb') or providers.get('imdb') or providers.get('IMDB')
                if isinstance(ident, str) and re.fullmatch(r'tt\d+', ident):
                    return ident
        return meta.get('id') or preview['id']

    def catalog(self, kind, cid, skip=0, search=None, genre=None, now=None, order='source'):
        """order='newest' shows a shelf's selection newest first; the source
        ranking still decides which titles are on it. Search keeps relevance."""
        now = time.time() if now is None else now
        newest = order == 'newest' and search is None
        with self.lock:
            self.prune_search_results(now)
            if search is not None:
                ids = self._search_rows(kind, search, now, verified=True)
                rows = (self.db.execute('SELECT * FROM titles WHERE type=? AND id=?',
                                       (kind, ident)).fetchone() for ident in ids)
            else:
                rows = self.db.execute('''SELECT t.* FROM membership m JOIN titles t ON t.type=m.type AND t.id=m.id
                  JOIN categories cat ON cat.id=m.category WHERE cat.active=1 AND cat.search_only=0 AND m.category=? AND t.type=? AND EXISTS
                  (SELECT 1 FROM checks c WHERE c.type=t.type AND c.parent=t.id AND c.status='available' AND c.expires>?)
                  ORDER BY m.rank,t.id''', (cid, kind, now + 60)).fetchall()
            result = []
            seen = set()
            for row in rows:
                preview = json.loads(row['preview'])
                meta = json.loads(row['meta'] or '{}')
                if error_meta(meta):
                    meta = {}
                genres = sorted(set(x for x in (preview.get('genres') or []) + (meta.get('genres') or []) if isinstance(x, str)))
                if genre and genre not in genres:
                    continue
                canonical = self.canonical_id(preview, meta)
                if canonical in seen:
                    continue
                seen.add(canonical)
                # Native discovery supplies fresh selection/title fields while
                # the original metadata provider supplies richer presentation.
                # Only fill display fields: copying the complete metadata could
                # expose unverified episode lists or change the playable identity.
                for field in ('logo', 'poster', 'background', 'landscapePoster', 'fanart',
                              'imdbRating', 'runtime', 'cast', 'director', 'writer',
                              'description', 'releaseInfo'):
                    if preview.get(field) in (None, '', []) and meta.get(field) not in (None, '', []):
                        preview[field] = meta[field]
                preview.pop('videos', None)
                preview.pop('streams', None)
                preview['genres'] = genres
                result.append((recency(kind, preview, meta, now), preview) if newest else preview)
                if search is not None and len(result) >= max(0, skip) + 100:
                    break
            if newest:
                # Stable: equal dates keep the source ranking.
                result.sort(key=lambda item: item[0], reverse=True)
                result = [preview for _, preview in result]
            return result[max(0, skip):max(0, skip) + 100]

    def genres(self, kind, now=None):
        """Genre facets come from the same currently verified pool as catalogues.

        Every verified title's documents are parsed for this, twice per manifest
        request; the answer may lag verification by a minute, never its truth."""
        now = time.time() if now is None else now
        with self.lock:
            cached = self._genres_cache.get(kind)
            if cached is not None and cached[0] > now:
                return cached[1]
            self.prune_search_results(now)
            rows = self.db.execute('''SELECT t.preview,t.meta FROM titles t WHERE t.type=? AND EXISTS
              (SELECT 1 FROM membership m JOIN categories cat ON cat.id=m.category
               WHERE m.type=t.type AND m.id=t.id AND cat.active=1) AND EXISTS
              (SELECT 1 FROM checks c WHERE c.type=t.type AND c.parent=t.id AND c.status='available' AND c.expires>?)''',
                                   (kind, now + 60)).fetchall()
            values = set()
            for row in rows:
                for data in (row['preview'], row['meta']):
                    for genre in json.loads(data or '{}').get('genres') or []:
                        if isinstance(genre, str) and genre.strip():
                            values.add(genre)
            values = sorted(values, key=folded)
            self._genres_cache[kind] = (now + 60, values)
            return values

    def meta(self, kind, ident, now=None):
        now = time.time() if now is None else now
        with self.lock:
            if not self.visible(kind, ident, now):
                return None
            row = self.db.execute('SELECT * FROM titles WHERE type=? AND id=?', (kind, ident)).fetchone()
            if not row:
                return None
            meta = json.loads(row['meta'] or row['preview'])
            if error_meta(meta):
                meta = json.loads(row['preview'])
            # Providers may answer an IMDb request with a TMDB parent id (or
            # vice versa). Jellyfin derives season ids from this field, so the
            # outgoing parent must match the indexed/search id. Retain the
            # provider alias explicitly; episode request ids and stored evidence
            # remain untouched.
            original = meta.get('id', '')
            ids = meta.get('ids') if isinstance(meta.get('ids'), dict) else {}
            if isinstance(original, str) and original != ident:
                if re.fullmatch(r'tmdb:[1-9]\d*', original):
                    if not ids.get('tmdb') and not any(meta.get(k) for k in ('tmdb_id', '_tmdbId', 'moviedb_id')):
                        meta['tmdb_id'] = original.split(':', 1)[1]
                elif re.fullmatch(r'tt\d+', original):
                    if not ids.get('imdb') and not any(meta.get(k) for k in ('imdb_id', '_imdbId')):
                        meta['imdb_id'] = original
            meta['id'] = ident
            if kind == 'series':
                # The series is confirmed (visible above); every aired episode is
                # listed and the playback profile decides on each when it is played.
                meta['videos'] = [v for v in meta.get('videos') or [] if isinstance(v, dict) and aired(v, now)]
            return meta

    def visible_alias(self, kind, ident, now=None):
        """The confirmed identity a client's other id for the same title maps to.

        Clients keep ids in their watch history. A title first seen as
        `tmdb:<n>` and indexed later under its IMDb id (or the reverse) must
        still open. Only an explicit TMDB/IMDb mapping links the two."""
        now = time.time() if now is None else now
        with self.lock:
            native = re.fullmatch(r'tmdb:([1-9]\d{0,17})', ident)
            if native:
                rows = self.db.execute('SELECT imdb_id FROM tmdb_ids WHERE kind=? AND tmdb_id=? AND imdb_id IS NOT NULL',
                                       (kind, int(native.group(1)))).fetchall()
                candidates = [row['imdb_id'] for row in rows]
            elif re.fullmatch(r'tt\d+', ident):
                rows = self.db.execute('SELECT tmdb_id FROM tmdb_ids WHERE kind=? AND imdb_id=?', (kind, ident)).fetchall()
                candidates = ['tmdb:' + str(row['tmdb_id']) for row in rows]
            else:
                return None
            for candidate in candidates:
                if candidate != ident and self.visible(kind, candidate, now):
                    return candidate
            return None

    def lookup(self, kind, ident):
        """Diagnostics for one title: why it is or is not published."""
        now = time.time()
        with self.lock:
            title = self.db.execute('SELECT type,id,priority,rank,meta,meta_checked,meta_due,meta_claimed FROM titles WHERE type=? AND id=?',
                                    (kind, ident)).fetchone()
            if title is None:
                return {'known': False}
            memberships = self.db.execute('SELECT category,rank FROM membership WHERE type=? AND id=? ORDER BY rank',
                                          (kind, ident)).fetchall()
            checks = self.db.execute('SELECT status,count(*),min(due),max(expires) FROM checks WHERE type=? AND parent=? GROUP BY status',
                                     (kind, ident)).fetchall()
            episodes = self.db.execute('SELECT count(*) FROM checks WHERE type=? AND parent=?', (kind, ident)).fetchone()[0]
            stored = json.loads(title['meta']) if title['meta'] else {}
            listed = stored.get('videos') or []
            return {'known': True, 'type': title['type'], 'id': title['id'], 'priority': title['priority'],
                    'stored_meta': bool(title['meta']), 'stored_videos': len(listed),
                    'stored_videos_aired': sum(1 for v in listed if aired(v, now)),
                    'rank': title['rank'], 'meta_checked': title['meta_checked'], 'meta_due': title['meta_due'],
                    'meta_claimed': title['meta_claimed'], 'episode_checks': episodes,
                    'memberships': [{'category': m['category'], 'rank': m['rank']} for m in memberships],
                    'checks': [{'status': c[0], 'count': c[1], 'earliest_due': c[2], 'latest_expiry': c[3]} for c in checks],
                    'visible': self.visible(kind, ident, now)}

    def exposed_categories(self):
        """Catalogues worth publishing: still crawling, or proven to contain titles.
        A catalogue that finished with nothing is dropped, so a stale or helper
        entry cannot leave a permanently empty shelf."""
        with self.lock:
            return self.db.execute('''SELECT c.* FROM categories c
              WHERE c.active=1 AND c.search_only=0 AND (c.done=0 OR EXISTS(SELECT 1 FROM membership m WHERE m.category=c.id))
              ORDER BY c.position''').fetchall()

    def status(self):
        now = time.time()
        with self.lock:
            self.prune_search_results(now)
            categories = []
            for c in self.db.execute('SELECT * FROM categories WHERE search_only=0 ORDER BY position').fetchall():
                count = self.db.execute('''SELECT count(*) FROM membership m WHERE category=? AND EXISTS
                  (SELECT 1 FROM checks c WHERE c.type=m.type AND c.parent=m.id AND c.status='available' AND c.expires>?)''',
                  (c['id'], now + 60)).fetchone()[0]
                categories.append({'name': c['name'], 'type': c['type'], 'active': bool(c['active']), 'verified_titles': count,
                                   'candidates': self.db.execute('SELECT count(*) FROM membership WHERE category=?', (c['id'],)).fetchone()[0],
                                   'index_complete': bool(c['done'])})
            return {
                'categories': categories,
                'search_candidates': dict(self.db.execute('''SELECT m.type,count(*) FROM membership m
                  JOIN categories c ON c.id=m.category WHERE c.search_only=1 GROUP BY m.type''').fetchall()),
                'checks': dict(self.db.execute('SELECT status,count(*) FROM checks GROUP BY status').fetchall()),
                'verified_now': self.db.execute("SELECT count(*) FROM checks WHERE status='available' AND expires>?", (now + 60,)).fetchone()[0],
                'retrying': self.db.execute('SELECT count(*) FROM checks WHERE failures>0').fetchone()[0],
                'pending': self.db.execute("SELECT count(*) FROM checks WHERE due<?", (now,)).fetchone()[0],
                'metadata_pending': self.db.execute("SELECT count(*) FROM titles WHERE meta_due<?", (now,)).fetchone()[0],
            }


class App:
    SEARCH_WAIT_SECONDS = 10

    def __init__(self, options, path):
        self.o = options
        self.store = Store(path, options.get('positive_hours', 12) * 3600, options.get('negative_hours', 24) * 3600,
                           options.get('max_episodes_per_series', 12),
                           catalog_refresh=options.get('catalog_refresh_hours', 6) * 3600)
        raw_catalogs = options.get('tmdb_catalogs') or '[]'
        try:
            catalogs = json.loads(raw_catalogs) if isinstance(raw_catalogs, str) else raw_catalogs
        except (TypeError, ValueError):
            raise ValueError('tmdb_catalogs must be a JSON array') from None
        if not isinstance(catalogs, list):
            raise ValueError('tmdb_catalogs must be a JSON array')
        self.tmdb = None
        if catalogs:
            self.tmdb = TMDBDiscovery(options.get('tmdb_api_key', ''), catalogs,
                                      language=options.get('tmdb_language', 'en-US'),
                                      resolve_identity=self.resolve_tmdb_identity)
            self.store.seed_tmdb_identities(time.time())
        # With a TMDB credential, title and episode metadata comes straight
        # from TMDB's API; no hosted metadata add-on is consulted.
        self.tmdb_meta = None
        if (options.get('tmdb_api_key') or '').strip():
            self.tmdb_meta = TMDBMetadata(TMDBClient(options['tmdb_api_key']).fetch,
                                          language=options.get('tmdb_language') or 'en-US')
            cleared = self.store.refresh_all_metadata('native_metadata_v1')
            if cleared:
                print('Discarded ' + str(cleared) + ' provider error cards stored as metadata', flush=True)
        adopted = self.store.adopt_title_level_checks()
        if adopted and adopted['series_checks_before']:
            print('Title-level verification: %(shows)d shows now keep %(series_checks_after)d of '
                  '%(series_checks_before)d episode checks' % adopted, flush=True)
        self.metadata_errors = 0
        self.direct_meta = {}
        self.direct_meta_lock = threading.Lock()
        self.direct_meta_slots = threading.BoundedSemaphore(3)
        self.ready = False
        self.error = 'Initialising'
        self.provider_errors_visible = False
        self.policy_lock = threading.RLock()
        self.inflight = set()
        self.check_queue = {}
        self.check_dispatches = 0
        self.stop = threading.Event()
        self.heartbeats = {}
        self.threads = {}
        self.worker_errors = {}
        self.interest_times = {}
        from search_jobs import SearchJobs
        self.search_jobs = SearchJobs(self.discover_search, self.stop)
        self.search_waiters = threading.BoundedSemaphore(4)
        self.pacing_lock = threading.Lock()
        self.next_stream_request = 0.0
        self.cooldown_until = 0.0
        self.instance_id = options.get('scanner_instance_id', 'cachedlibrary')
        self.delay = float(options.get('check_delay_seconds', 2))
        self.base = (options.get('aiostreams_url') or '').rstrip('/')
        self.source = self.stremio(options.get('stremio_uuid'), options.get('stremio_encrypted_password'))
        # Catalogue definitions come from a profile that is never switched over, so a
        # fresh install can still bootstrap after the family catalogues are hidden.
        self.catalog_source = self.stremio(
            options.get('catalog_uuid') or options.get('stremio_uuid'),
            options.get('catalog_encrypted_password') or options.get('stremio_encrypted_password'))
        self.o['endpoint_token'] = self.resolve_token(options.get('endpoint_token'))
        if self.catalog_source is None:
            self.catalog_source = self.source

    def resolve_tmdb_identity(self, kind, tmdb_id):
        now = time.time()
        cached = self.store.get_tmdb_identity(kind, tmdb_id, now)
        if cached is not None:
            return cached['imdb_id']
        imdb = self.tmdb.external_id(kind, tmdb_id)
        self.store.set_tmdb_identity(kind, tmdb_id, imdb, now + (604800 if imdb else 86400))
        return imdb

    def stremio(self, uuid, encrypted):
        if not uuid or not encrypted:
            return None
        return self.base + '/stremio/' + quote(uuid, safe='') + '/' + quote(encrypted, safe='')

    def resolve_token(self, token):
        """Use the configured token, otherwise generate one and remember it, so a
        fresh install can start without hand-crafted secrets."""
        token = (token or '').strip()
        if token:
            return token
        token = self.store.setting('endpoint_token') or secrets.token_urlsafe(32)
        self.store.setting('endpoint_token', token)
        return token

    def config_problems(self):
        problems = []
        if not self.base.startswith(('http://', 'https://')):
            problems.append('aiostreams_url must be an http(s) URL')
        if not self.o.get('active_uuid') or not self.o.get('active_password'):
            problems.append('active_uuid and active_password are required')
        if not self.o.get('stremio_uuid') or not self.o.get('stremio_encrypted_password'):
            problems.append('stremio_uuid and stremio_encrypted_password are required')
        if not self.o.get('catalog_uuid') or not self.o.get('catalog_encrypted_password'):
            problems.append('A separate original catalogue/metadata profile is required')
        elif self.o.get('catalog_uuid') == self.o.get('stremio_uuid'):
            problems.append('Catalogue metadata must not use the filtered playback profile')
        if self.o.get('active_uuid') != self.o.get('stremio_uuid'):
            problems.append('The policy and stream profile UUIDs must match')
        if len(self.o['endpoint_token']) < 24:
            problems.append('endpoint_token must be at least 24 characters when set')
        return problems

    def is_upstream(self, catalog):
        """A browsable upstream catalogue, as opposed to one of our own or a search helper."""
        cid = catalog.get('id')
        if not cid or catalog.get('type') not in ('movie', 'series'):
            return False
        if is_scanner_catalog(cid, self.instance_id):
            return False
        return not any(e.get('name') == 'search' and e.get('isRequired') for e in catalog.get('extra', []))

    def upstream_catalogs(self):
        manifest = self.request('/manifest.json', catalog=True)
        if (not isinstance(manifest, dict) or manifest.get('error') or manifest.get('errors')
                or not isinstance(manifest.get('catalogs'), list) or not manifest['catalogs']
                or any(not isinstance(c, dict) for c in manifest['catalogs'])):
            # Local catalogues must not mask a failed/empty source manifest and
            # accidentally retire curated shelves or their sole confirmations.
            raise ValueError('Invalid or empty source catalogue manifest')
        if any(is_scanner_catalog(c.get('id', ''), self.instance_id) for c in manifest.get('catalogs', [])):
            raise ValueError('The original catalogue profile must not include Cached Media Library')
        catalogs = [c for c in manifest.get('catalogs', []) if self.is_upstream(c)]
        if self.tmdb:
            # Definitions are local and remain available even if TMDB is down.
            # Reuse source IDs so Infuse libraries and confirmations survive.
            local = self.tmdb.manifest_catalogs()
            keys = self.tmdb.claimed()
            catalogs = local + [c for c in catalogs if (c['type'], c['id']) not in keys]
        return catalogs

    def pace_stream(self):
        interval = 60 / max(1, self.o.get('stream_requests_per_minute', 30))
        while not self.stop.is_set():
            with self.pacing_lock:
                now = time.monotonic()
                wait = max(self.next_stream_request, self.cooldown_until) - now
                if wait <= 0:
                    self.next_stream_request = now + interval
                    return
            self.stop.wait(min(wait, 5))
        raise RuntimeError('Stopping')

    def backoff(self, retry_after=None):
        try:
            seconds = float(retry_after)
        except (TypeError, ValueError):
            try:
                seconds = parsedate_to_datetime(retry_after).timestamp() - time.time()
            except (TypeError, ValueError, AttributeError):
                seconds = 20
        with self.pacing_lock:
            self.cooldown_until = max(self.cooldown_until, time.monotonic() + min(300, max(20, seconds)))

    def request(self, path, config=False, catalog=False):
        """Read-only. `config=True` reads profile settings over the dashboard API,
        `catalog=True` reads from the catalogue source profile."""
        headers = {'User-Agent': 'CachedMediaLibrary/0.1', 'Content-Type': 'application/json'}
        if config:
            raw = self.o['active_uuid'] + ':' + self.o['active_password']
            headers['Authorization'] = 'Basic ' + base64.b64encode(raw.encode()).decode()
            url = self.base + path
        else:
            url = (self.catalog_source if catalog else self.source) + path
        is_stream = path.startswith('/stream/')
        if is_stream:
            self.pace_stream()
        try:
            with urlopen(Request(url, headers=headers), timeout=65) as response:
                return json.load(response)
        except HTTPError as exc:
            if is_stream and exc.code in (429, 503):
                self.backoff(exc.headers.get('Retry-After'))
            raise

    def check_policy(self, config):
        if config.get('parentConfig') or config.get('variants'):
            return 'Inherited or conditional playback policies require a resolved scanner policy'
        if not config.get('excludeUncached'):
            return 'AIOStreams is not excluding uncached streams'
        if not any(e.get('enabled') and e.get('expression', '').strip() == STRICT_FILTER for e in config.get('requiredStreamExpressions', [])):
            return 'AIOStreams is not requiring a cached TorBox stream'
        return None

    def synchronize(self):
        problems = self.config_problems()
        if problems:
            raise ValueError('; '.join(problems))
        config = self.request('/api/v1/user', config=True)['data']['userData']
        problem = self.check_policy(config)
        if problem:
            raise ValueError(problem)
        catalogs = self.upstream_catalogs()
        if not catalogs:
            raise ValueError('no upstream catalogues found in the profile manifest')
        fingerprint = policy_fingerprint(config)
        legacy = policy_fingerprint(config, legacy=True)
        with self.policy_lock:
            self.provider_errors_visible = not config.get('hideErrors') and 'stream' not in config.get('hideErrorsForResources', [])
            stored = self.store.setting('policy')
            changed = stored not in (fingerprint, legacy)
            if not changed and stored != fingerprint:
                # Same accepted-stream policy under the pre-0.12.1 hash.
                self.store.setting('policy', fingerprint)
            if changed:
                self.ready = False
            self.store.add_categories(catalogs, self.instance_id)
            self.store.prune_search_results(time.time())
            self.store.configure_crawl(self.o.get('max_candidates_per_category', 250),
                                       self.o.get('catalog_refresh_hours', 6),
                                       self.crawl_revision())
            if changed:
                self.store.invalidate()
                self.store.setting('policy', fingerprint)
                with self.store.lock:
                    self.check_queue.clear()
            recovery=self.o.get('recovery_snapshot')
            if recovery:
                digest=hashlib.sha256(recovery.encode()).hexdigest()
                if digest not in (self.store.setting('applied_recovery_snapshots') or []):
                    if len(recovery)>4*1024*1024:
                        raise ValueError('Recovery snapshot exceeds the size limit')
                    try:
                        compressed=base64.b64decode(recovery,altchars=b'-_',validate=True)
                        decoder=zlib.decompressobj()
                        raw=decoder.decompress(compressed,16*1024*1024+1)
                        if not decoder.eof or decoder.unused_data or len(raw)>16*1024*1024:
                            raise ValueError('Recovery snapshot exceeds the decoded size limit')
                        snapshot=json.loads(raw)
                    except Exception:
                        raise ValueError('Invalid encoded recovery snapshot') from None
                    result=self.store.recover_confirmations(snapshot,fingerprint,digest)
                    print('Recovered '+str(result['restored'])+' still-valid confirmations',flush=True)
            reconciled = self.store.reconcile_alias_confirmations(fingerprint)
            if reconciled['shared']:
                print('Reconciled ' + str(reconciled['shared']) + ' episode confirmations across explicit title aliases', flush=True)
            self.ready, self.error = True, None
            self.store.setting('last_sync', time.time())

    def crawl_revision(self):
        revision = self.o.get('catalog_revision', '')
        if self.tmdb:
            # Filter edits trigger one refresh, never invalidate stream proofs.
            selection = {'catalogs': self.o['tmdb_catalogs'],
                         'language': self.o.get('tmdb_language', 'en-US')}
            return revision + ':tmdb:' + hashlib.sha256(encode(selection).encode()).hexdigest()
        return revision

    def sync_loop(self):
        while not self.stop.is_set():
            try:
                self.synchronize()
            except Exception as exc:
                # urllib errors embed the request URL, which carries credentials, so
                # only our own validation text is repeated verbatim.
                if isinstance(exc, HTTPError):
                    detail = ' HTTP ' + str(exc.code)
                elif isinstance(exc, ValueError):
                    detail = ': ' + str(exc)
                else:
                    detail = ''
                self.ready, self.error = False, 'Synchronisation failed (' + type(exc).__name__ + detail + ')'
                print(self.error, flush=True)
            self.heartbeats['sync'] = time.time()
            self.stop.wait(300 if self.ready else 60)

    def crawl_loop(self):
        while not self.stop.is_set():
            self.heartbeats['crawl'] = time.time()
            if not self.ready:
                self.stop.wait(3)
                continue
            with self.store.lock:
                cats = self.store.db.execute('SELECT * FROM categories WHERE active=1 AND search_only=0 ORDER BY offset,position').fetchall()
            worked = False
            for cat in cats:
                if cat['done'] and cat['refresh'] > time.time():
                    continue
                offset = 0 if cat['done'] else cat['offset']
                path = '/catalog/' + cat['type'] + '/' + quote(cat['upstream'], safe='')
                path += ('/skip=' + str(offset) if offset else '') + '.json'
                try:
                    native = self.tmdb and self.tmdb.has_catalog(cat['type'], cat['upstream'])
                    result = (self.tmdb.catalog(cat['type'], cat['upstream'], offset) if native
                              else self.request(path, catalog=True))
                    if not isinstance(result.get('metas'), list):
                        raise ValueError('Invalid catalog response')
                    if result.get('error'):
                        raise ValueError('Upstream catalogue reported an error')
                    self.store.add_page(cat, result['metas'], offset,
                                        self.o.get('max_candidates_per_category', 250),
                                        **({'complete': result['complete'], 'next_offset': result['next_offset']}
                                           if native else {}))
                except Exception as exc:
                    with self.store.lock:
                        self.store.db.execute('UPDATE categories SET done=1,refresh=? WHERE id=? AND active=1 AND generation=?',
                                              (time.time() + 600, cat['id'], cat['generation']))
                        self.store.db.commit()
                    print('Catalogue retry scheduled: ' + type(exc).__name__, flush=True)
                worked = True
                self.heartbeats['crawl'] = time.time()
                self.stop.wait(1)
            if not worked:
                self.stop.wait(30)

    def claim_meta(self):
        """Claim one title for metadata fetching. Episode lists can be megabytes for
        long-running shows, so this runs in several threads and must not double-pick."""
        now = time.time()
        with self.store.lock:
            row = self.store.db.execute('''SELECT t.type,t.id FROM titles t WHERE t.meta_due<? AND t.meta_claimed<?
              AND EXISTS(SELECT 1 FROM membership m JOIN categories cat ON cat.id=m.category WHERE m.type=t.type AND m.id=t.id AND cat.active=1)
              AND (t.type='series' OR EXISTS(SELECT 1 FROM checks c WHERE c.type=t.type AND c.parent=t.id AND c.status='available'))
              ORDER BY (t.scan_touched<0) DESC,(t.meta_checked>0),t.priority,t.rank,t.meta_checked,t.id LIMIT 1''', (now, now)).fetchone()
            if row:
                self.store.db.execute('UPDATE titles SET meta_claimed=? WHERE type=? AND id=?',
                                      (now + 900, row['type'], row['id']))
                self.store.db.commit()
            return row

    def discover_search(self, kind, query):
        if not self.ready or not self.tmdb:
            raise RuntimeError('Search discovery is not ready')
        result = self.tmdb.search(kind, query, deadline=time.monotonic() + 20)
        with self.policy_lock:
            if not self.ready:
                raise RuntimeError('Search discovery is not ready')
            ids = self.store.add_search_results(kind, result['metas'], time.time())
            for ident in reversed(ids):
                self.prioritize(kind, ident=ident)
        return ids

    def search_worker(self, number):
        name = 'search' + str(number)
        while not self.stop.is_set():
            self.heartbeats[name] = time.time()
            if not self.ready:
                self.stop.wait(1)
                continue
            self.search_jobs.run_one()

    def search_catalog(self, kind, query, skip=0, genre=None):
        # Local matches remain usable during a TMDB outage. Remote metadata is
        # only a candidate: the normal workers must establish cached availability.
        if (not isinstance(query, str) or not 1 <= len(query.strip()) <= 200
                or not any(c.isalnum() for c in query) or not self.ready or self.stop.is_set()):
            return []
        self.prioritize(kind, search=query)
        job = self.search_jobs.submit(kind, query) if self.tmdb else None
        metas = self.store.catalog(kind, 'cached-search', skip, query, genre)
        if job is None or metas:
            return metas
        # The HTTP server creates threads per request. Bound waiters as well as
        # remote jobs so repeated searches cannot keep unlimited threads alive.
        if not self.search_waiters.acquire(blocking=False):
            return metas
        try:
            deadline = time.monotonic() + self.SEARCH_WAIT_SECONDS
            while self.ready and not self.stop.is_set():
                if job['done'].is_set() and (job['error'] or not job['ids']):
                    return metas
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return metas
                self.stop.wait(min(1, remaining))
                if not self.ready or self.stop.is_set():
                    return []
                metas = self.store.catalog(kind, 'cached-search', skip, query, genre)
                if metas:
                    return metas
            return []
        finally:
            self.search_waiters.release()

    def prioritize(self, kind, ident=None, search=None):
        """An actual client visit can advance pending work, never its verdict."""
        now = time.time()
        with self.store.lock:
            if ident is not None:
                rows = self.store.db.execute('''SELECT t.id FROM titles t WHERE t.type=? AND t.id=?
                  AND EXISTS(SELECT 1 FROM membership m JOIN categories cat ON cat.id=m.category
                             WHERE m.type=t.type AND m.id=t.id AND cat.active=1)''', (kind,ident)).fetchall()
                ids = [row['id'] for row in rows]
            else:
                ids = self.store.search_matches(kind, search or '', limit=20)
            promoted = False
            for ident in ids:
                key = (kind,ident)
                if self.interest_times.get(key,0) > now-300:
                    continue
                self.interest_times[key] = now
                self.store.db.execute('UPDATE titles SET scan_touched=? WHERE type=? AND id=?',(-now,kind,ident))
                promoted = True
            if promoted:
                self.check_queue.clear()
                self.store.db.commit()
            if len(self.interest_times)>1000:
                self.interest_times = {k:v for k,v in self.interest_times.items() if v>now-300}

    def metadata_worker(self, number):
        while not self.stop.is_set():
            self.heartbeats['metadata' + str(number)] = time.time()
            if not self.ready:
                self.stop.wait(3)
                continue
            row = self.claim_meta()
            if row is None:
                self.stop.wait(5)
                continue
            self.fetch_meta(row['type'], row['id'])
            self.stop.wait(0.2)

    def fetch_meta(self, kind, ident):
        # Identities TMDB cannot address (for example a curated source list's
        # kitsu: ids) keep the source profile's own provider for that namespace.
        if self.tmdb_meta is None or not re.fullmatch(r'tt\d{7,12}|tmdb:[1-9]\d{0,17}', ident):
            try:
                result = self.request('/meta/' + kind + '/' + quote(ident, safe='') + '.json', catalog=True)
                self.store.save_meta(kind, ident, result.get('meta'), time.time())
            except Exception:
                self.store.save_meta(kind, ident, None, time.time())
            return
        try:
            meta, tmdb_id = self.tmdb_meta.meta(kind, ident, self.store.tmdb_hint(kind, ident))
            imdb = meta.get('imdb_id')
            if isinstance(imdb, str) and re.fullmatch(r'tt\d+', imdb):
                self.store.set_tmdb_identity(kind, tmdb_id, imdb, time.time() + 604800)
            self.store.save_meta(kind, ident, meta, time.time(), keep_identity=True)
        except TMDBNotFound:
            # Authoritative absence: keep what is stored and look again tomorrow.
            self.store.save_meta(kind, ident, None, time.time(), retry=86400)
        except Exception:
            self.metadata_errors += 1
            self.store.save_meta(kind, ident, None, time.time())

    DIRECT_META_TTL = 6 * 3600
    DIRECT_META_MISS_TTL = 3600
    DIRECT_META_ERROR_TTL = 300
    DIRECT_META_CACHE = 500

    def title_meta(self, kind, ident):
        """Details for a title requested by id.

        Shelves and search publish confirmed titles only. A client also asks
        for ids it already holds (Continue Watching, history, favourites) for
        titles that left the shelves or that it knows under another id. Those
        must still show their name and artwork; whether they play is decided
        by the playback profile, as for any title."""
        meta = self.store.meta(kind, ident)
        if meta is not None:
            return meta
        alias = self.store.visible_alias(kind, ident)
        if alias is not None:
            meta = self.store.meta(kind, alias)
            if meta is not None:
                meta['id'] = ident
                return meta
        return self.direct_title_meta(kind, ident)

    def direct_title_meta(self, kind, ident):
        if self.tmdb_meta is None or not re.fullmatch(r'tt\d{7,12}|tmdb:[1-9]\d{0,17}', ident):
            return None
        key = (kind, ident)
        now = time.time()
        with self.direct_meta_lock:
            cached = self.direct_meta.get(key)
            if cached is not None and cached[0] > now:
                return copy.deepcopy(cached[1])
        if not self.direct_meta_slots.acquire(timeout=20):
            return None
        try:
            try:
                meta, tmdb_id = self.tmdb_meta.meta(kind, ident, self.store.tmdb_hint(kind, ident))
                imdb = meta.get('imdb_id')
                if isinstance(imdb, str) and re.fullmatch(r'tt\d+', imdb):
                    self.store.set_tmdb_identity(kind, tmdb_id, imdb, time.time() + 604800)
                meta['id'] = ident
                if kind == 'series':
                    meta['videos'] = [v for v in meta.get('videos') or [] if isinstance(v, dict) and aired(v, now)]
                ttl = self.DIRECT_META_TTL
            except TMDBNotFound:
                meta, ttl = None, self.DIRECT_META_MISS_TTL
            except Exception:
                self.metadata_errors += 1
                meta, ttl = None, self.DIRECT_META_ERROR_TTL
        finally:
            self.direct_meta_slots.release()
        with self.direct_meta_lock:
            if len(self.direct_meta) >= self.DIRECT_META_CACHE:
                for stale in sorted(self.direct_meta, key=lambda k: self.direct_meta[k][0])[:self.DIRECT_META_CACHE // 5]:
                    del self.direct_meta[stale]
            self.direct_meta[key] = (now + ttl, meta)
        return copy.deepcopy(meta)

    def next_check(self, preferred):
        with self.store.lock:
            now = time.time()
            self.check_dispatches += 1
            # One in four dispatch opportunities can serve explicit client
            # interest before renewals. Otherwise a large renewal backlog can
            # indefinitely delay the first check of a newly searched title.
            # Keep the shared request pacing and provider retry deadlines intact.
            if self.check_dispatches % 4 == 0:
                requested = self.store.db.execute('''SELECT t.type,t.id FROM titles t
                  WHERE t.scan_touched<0 AND EXISTS
                  (SELECT 1 FROM membership m JOIN categories cat ON cat.id=m.category
                   WHERE m.type=t.type AND m.id=t.id AND cat.active=1)
                  AND EXISTS(SELECT 1 FROM checks c WHERE c.type=t.type AND c.parent=t.id AND c.due<?)
                  ORDER BY t.scan_touched,t.rank,t.id LIMIT ?''',
                  (now, max(16, len(self.inflight) + 1))).fetchall()
                # Select parents first, then use the (type,parent,due) index.
                # Joining every due episode to titles before LIMIT can lock out
                # browsing for minutes on a library with hundreds of thousands
                # of episode checks.
                for title in requested:
                    checks = self.store.db.execute('''SELECT * FROM checks WHERE type=? AND parent=? AND due<?
                      ORDER BY (attempted>0),priority,due,id LIMIT ?''',
                      (title['type'], title['id'], now, len(self.inflight) + 1)).fetchall()
                    for row in checks:
                        key = (row['type'], row['id'], row['parent'])
                        if key in self.inflight:
                            continue
                        self.inflight.add(key)
                        # A series receives one prompt initial probe; its remaining
                        # episodes then share the ordinary rotating scan budget.
                        self.store.db.execute('UPDATE titles SET scan_touched=? WHERE type=? AND id=?',
                                              (now,row['type'],row['parent']))
                        self.store.db.commit()
                        return row
            # Renew still-visible confirmations first. Expired evidence no longer
            # protects a visible title and must share the ordinary scan budget;
            # otherwise error-only retries could monopolise this priority forever.
            rows = self.store.db.execute('''SELECT c.* FROM checks c
              WHERE c.status='available' AND c.due<? AND c.expires>? AND EXISTS
              (SELECT 1 FROM membership m JOIN categories cat ON cat.id=m.category
               WHERE m.type=c.type AND m.id=c.parent AND cat.active=1)
              ORDER BY c.due LIMIT 100''', (now, now + 60)).fetchall()
            for row in rows:
                key = (row['type'], row['id'], row['parent'])
                if key not in self.inflight:
                    self.inflight.add(key)
                    return row
            # Each kind owns its pending batch. A series batch must never consume
            # a worker's movie turn (or vice versa) while both have work available.
            for kind in (preferred, 'series' if preferred == 'movie' else 'movie'):
                queue = self.check_queue.setdefault(kind, deque())
                while queue:
                    queued = queue.popleft()
                    row = self.store.db.execute('''SELECT c.* FROM checks c WHERE c.type=? AND c.id=? AND c.parent=?
                      AND c.due<? AND EXISTS(SELECT 1 FROM membership m JOIN categories cat ON cat.id=m.category
                      WHERE m.type=c.type AND m.id=c.parent AND cat.active=1)''', (*queued, now)).fetchone()
                    if row is not None and queued not in self.inflight:
                        self.inflight.add(queued)
                        return row
                # Fetch more than one parent so a slow in-flight request cannot
                # make this kind appear idle while another title is ready.
                titles = self.store.db.execute('''SELECT t.type,t.id,t.scan_touched,
                  EXISTS(SELECT 1 FROM checks c WHERE c.type=t.type AND c.parent=t.id
                    AND c.status='available' AND c.expires>?) AS verified
                  FROM titles t WHERE t.type=? AND EXISTS
                  (SELECT 1 FROM membership m JOIN categories cat ON cat.id=m.category
                    WHERE m.type=t.type AND m.id=t.id AND cat.active=1)
                  AND EXISTS(SELECT 1 FROM checks c WHERE c.type=t.type AND c.parent=t.id AND c.due<?)
                  ORDER BY (t.scan_touched>0),t.scan_touched,t.priority,t.rank,t.id LIMIT ?''',
                  (now + 60, kind, now, max(16, len(self.inflight) + 1))).fetchall()
                # During the first pass spend one request on each show before
                # expanding an already visible show's episode list. A client
                # request (negative scan_touched) deliberately bypasses this.
                initial_pass = any(t['scan_touched'] == 0 for t in titles)
                for title in titles:
                    requested = title['scan_touched'] < 0
                    batch = self.o.get('max_episodes_per_series', 12)
                    if kind == 'movie' or (not requested and (initial_pass or not title['verified'])):
                        batch = 1
                    rows = self.store.db.execute('''SELECT * FROM checks WHERE type=? AND parent=? AND due<?
                      ORDER BY (attempted>0),priority,due,id LIMIT ?''',
                      (kind, title['id'], now, batch + len(self.inflight))).fetchall()
                    rows = [r for r in rows if (r['type'],r['id'],r['parent']) not in self.inflight][:batch]
                    if not rows:
                        continue
                    self.store.db.execute('UPDATE titles SET scan_touched=? WHERE type=? AND id=?', (now, kind, title['id']))
                    self.store.db.commit()
                    queue.extend((r['type'],r['id'],r['parent']) for r in rows[1:])
                    row = rows[0]
                    self.inflight.add((row['type'],row['id'],row['parent']))
                    return row
            return None

    def worker(self, number):
        turn = number
        while not self.stop.is_set():
            self.heartbeats['worker' + str(number)] = time.time()
            if not self.ready:
                self.stop.wait(3)
                continue
            row = self.next_check('movie' if turn % 2 == 0 else 'series')
            turn += 1
            if row is None:
                self.stop.wait(3)
                continue
            try:
                generation = self.store.setting('policy')
                try:
                    result = self.request('/stream/' + row['type'] + '/' + quote(row['id'], safe='') + '.json')
                    verdict, count = stream_verdict(result)
                    if verdict == 'unavailable' and not self.provider_errors_visible:
                        # A filtering card may describe one provider while another
                        # provider's failure was hidden by the playback profile.
                        verdict = 'error'
                except Exception:
                    verdict, count = 'error', 0
                with self.policy_lock:
                    if self.ready and generation == self.store.setting('policy'):
                        self.store.record(row['type'], row['id'], row['parent'], verdict, count, time.time())
            finally:
                with self.store.lock:
                    self.inflight.discard((row['type'], row['id'], row['parent']))
            self.stop.wait(self.delay)

    def manifest(self):
        catalogs = []
        genres = {kind: self.store.genres(kind) for kind in ('movie', 'series')}
        for cat in self.store.exposed_categories():
            extras = [{'name': 'skip', 'isRequired': False}]
            if genres[cat['type']]:
                extras.append({'name': 'genre', 'isRequired': False, 'options': genres[cat['type']]})
            catalogs.append({'id': cat['id'], 'type': cat['type'], 'name': cat['name'], 'extra': extras})
        for kind in ('movie', 'series'):
            catalogs.append({'id': 'cached-search', 'type': kind, 'name': 'Available ' + kind + ' search',
                             'extra': [{'name': 'search', 'isRequired': True}, {'name': 'skip', 'isRequired': False}]})
        return {'id': 'local.cached.media.library', 'version': APP_VERSION, 'name': 'Cached Media Library',
                'description': 'Recently verified cached streams matching your AIOStreams filters. Metadata only.',
                'types': ['movie', 'series'],
                'resources': ['catalog', {'name': 'meta', 'types': ['movie', 'series'], 'idPrefixes': ['tt', 'tmdb:']}],
                'catalogs': catalogs, 'behaviorHints': {'configurable': False}, 'cacheMaxAge': 30}

    def guarded(self, name, function):
        while not self.stop.is_set():
            try:
                function()
            except Exception as exc:
                self.worker_errors[name] = {'type': type(exc).__name__, 'at': time.time()}
                print('Restarting '+name+' after '+type(exc).__name__, flush=True)
            if not self.stop.is_set():
                self.stop.wait(5)

    def start(self):
        threads = [('sync', self.sync_loop), ('crawl', self.crawl_loop)]
        if self.tmdb:
            threads += [('search' + str(i), lambda i=i: self.search_worker(i)) for i in range(2)]
        threads += [('metadata' + str(i), lambda i=i: self.metadata_worker(i)) for i in range(self.o.get('metadata_workers', 2))]
        threads += [('worker' + str(i), lambda i=i: self.worker(i)) for i in range(self.o.get('workers', 2))]
        for name, func in threads:
            self.heartbeats[name] = time.time()
            thread = threading.Thread(target=self.guarded, args=(name, func), name=name, daemon=True)
            self.threads[name] = thread
            thread.start()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # Request paths carry the private endpoint token.

    def send(self, value, status=200):
        data = encode(value).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Access-Control-Allow-Origin', '*')
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        app = self.server.app
        split = urlsplit(self.path)
        path = split.path
        if path in ('/', '/health', '/status') and parse_qs(split.query).get('lookup'):
            ident = parse_qs(split.query)['lookup'][0]
            kind = 'series'
            if ':' in ident and ident.split(':', 1)[0] in ('movie', 'series'):
                kind, ident = ident.split(':', 1)
            found = app.store.lookup(kind, ident)
            if not found.get('known') and kind == 'series':
                found = app.store.lookup('movie', ident)
            self.send({'lookup': found})
            return
        if path in ('/', '/health', '/status'):
            status = {'ready': app.ready, 'issue': app.error, 'last_policy_sync': app.store.setting('last_sync'),
                      'recovery': app.store.setting('last_recovery'),
                      'discovery': {'provider': 'direct-tmdb' if app.tmdb else 'source-profile',
                                    'local_catalogs': len(app.tmdb.manifest_catalogs()) if app.tmdb else 0},
                      'metadata': {'provider': 'direct-tmdb' if app.tmdb_meta else 'source-profile',
                                   'errors': app.metadata_errors,
                                   'identity_conflicts': len(app.store.identity_conflicts),
                                   # Shows whose TMDB episode numbering shares nothing with
                                   # their existing checks; their stored episodes are kept.
                                   'identity_conflict_titles': sorted(
                                       k + ':' + i for k, i in list(app.store.identity_conflicts))[:50]},
                      'verification': {'series': 'title-probes', 'migration': app.store.setting('title_level_checks_v1')},
                      'worker_errors': app.worker_errors,
                      'workers_alive': {k: v.is_alive() for k,v in app.threads.items()},
                      'worker_ages': {k: round(time.time() - v) for k, v in app.heartbeats.items()}, **app.store.status()}
            unhealthy = not app.ready or any(v > 420 for v in status['worker_ages'].values())
            self.send(status, 503 if path == '/health' and unhealthy else 200)
            return
        parts = path.strip('/').split('/')
        if len(parts) < 2 or not hmac.compare_digest(parts[0], app.o['endpoint_token']):
            self.send({'error': 'Not found'}, 404)
            return
        if not app.ready:
            self.send({'error': 'Availability index is synchronising', 'cacheMaxAge': 0}, 503)
            return
        if parts[1] == 'manifest.json':
            self.send(app.manifest())
            return
        if len(parts) not in (4, 5) or parts[2] not in ('movie', 'series') or not parts[-1].endswith('.json'):
            self.send({'error': 'Not found'}, 404)
            return
        kind = parts[2]
        ident = unquote(parts[3].removesuffix('.json') if len(parts) == 4 else parts[3])
        if parts[1] == 'meta':
            app.prioritize(kind,ident=ident)
            self.send({'meta': app.title_meta(kind, ident), 'cacheMaxAge': 30, 'staleRevalidate': 0, 'staleError': 0})
            return
        if parts[1] != 'catalog':
            self.send({'error': 'Not found'}, 404)
            return
        extra = parse_qs(parts[4][:-5]) if len(parts) == 5 else {}
        try:
            skip = max(0, int(extra.get('skip', ['0'])[0]))
        except ValueError:
            skip = 0
        search = extra.get('search', [None])[0]
        if ident == 'cached-search':
            metas = app.search_catalog(kind, search, skip, extra.get('genre', [None])[0]) if search else []
        else:
            metas = app.store.catalog(kind, ident, skip, None, extra.get('genre', [None])[0],
                                      order=app.o.get('shelf_order', 'newest'))
        self.send({'metas': metas, 'cacheMaxAge': 30, 'staleRevalidate': 0, 'staleError': 0})


if __name__ == '__main__':
    with open(os.environ.get('OPTIONS_PATH', '/data/options.json')) as f:
        options = json.load(f)
    try:
        app = App(options, os.environ.get('DATABASE_PATH', '/data/availability.sqlite'))
    except Exception as exc:  # Never dump a traceback for a configuration problem.
        print('Cached Media Library cannot start: ' + type(exc).__name__ + ': ' + str(exc), flush=True)
        raise SystemExit(1)
    app.start()
    server = ThreadingHTTPServer(('0.0.0.0', 8097), Handler)
    server.app = app
    print('Cached Media Library listening; metadata only', flush=True)
    print('Add this manifest URL to AIOStreams as a custom add-on:', flush=True)
    print('  http://HOME_ASSISTANT_HOST:8097/' + app.o['endpoint_token'] + '/manifest.json', flush=True)
    server.serve_forever()
