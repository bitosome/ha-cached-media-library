"""A title requested by id must open even when it is not on a shelf right now."""
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from server import App
from tmdb_metadata import TMDBError
from test_tmdb_metadata import TMDBMetadataTests, Transport


MOVIE = {'id': 10527, 'title': 'Madagascar: Escape 2 Africa', 'overview': 'Zoo.', 'release_date': '2008-10-30',
         'runtime': 89, 'imdb_id': 'tt0479952', 'external_ids': {'imdb_id': 'tt0479952'}, 'poster_path': '/m.jpg'}


class TitleMetaByIdTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        options = {'aiostreams_url': 'http://aio.invalid', 'active_uuid': 'active', 'active_password': 'p',
                   'stremio_uuid': 'active', 'stremio_encrypted_password': 'e', 'catalog_uuid': 'source',
                   'catalog_encrypted_password': 'e', 'tmdb_api_key': 'a' * 32}
        self.app = App(options, self.temp.name + '/db')
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self.app.store.db.close)
        self.addCleanup(self.app.stop.set)
        self.app.request = lambda path, **kwargs: self.fail('Metadata must not request AIOStreams: ' + path)
        self.store = self.app.store
        self.store.add_categories([{'id': 'movies', 'type': 'movie', 'name': 'Movies'},
                                   {'id': 'series', 'type': 'series', 'name': 'Series'}], 'scanner')
        self.now = time.time()

    def confirm_movie(self, ident, name='Madagascar: Escape 2 Africa'):
        cat = self.store.db.execute("SELECT * FROM categories WHERE type='movie'").fetchone()
        self.store.add_page(cat, [{'id': ident, 'name': name}], 0, 100)
        self.store.save_meta('movie', ident, {'id': ident, 'type': 'movie', 'name': name, 'poster': 'p'}, self.now)
        self.store.record('movie', ident, ident, 'available', 1, self.now)

    def test_tmdb_id_opens_the_confirmed_imdb_title(self):
        self.confirm_movie('tt0479952')
        self.store.set_tmdb_identity('movie', 10527, 'tt0479952', self.now + 3600)
        self.app.tmdb_meta._fetch = Transport({})  # Must not be needed.
        meta = self.app.title_meta('movie', 'tmdb:10527')
        self.assertEqual((meta['id'], meta['name']), ('tmdb:10527', 'Madagascar: Escape 2 Africa'))
        self.assertEqual(self.app.tmdb_meta._fetch.calls, [])

    def test_imdb_id_opens_the_confirmed_tmdb_title(self):
        self.confirm_movie('tmdb:10527')
        self.store.set_tmdb_identity('movie', 10527, 'tt0479952', self.now + 3600)
        self.assertEqual(self.app.title_meta('movie', 'tt0479952')['id'], 'tt0479952')

    def test_title_off_every_shelf_is_read_from_tmdb_and_cached(self):
        transport = Transport({'/movie/10527': MOVIE})
        self.app.tmdb_meta._fetch = transport
        meta = self.app.title_meta('movie', 'tmdb:10527')
        self.assertEqual((meta['id'], meta['name'], meta['imdb_id']),
                         ('tmdb:10527', 'Madagascar: Escape 2 Africa', 'tt0479952'))
        calls = len(transport.calls)
        meta['name'] = 'changed by caller'
        self.assertEqual(self.app.title_meta('movie', 'tmdb:10527')['name'], 'Madagascar: Escape 2 Africa')
        self.assertEqual(len(transport.calls), calls)  # Served from the cache.
        # The direct answer is not availability evidence: shelves stay empty.
        self.assertEqual(self.store.catalog('movie', self.store.db.execute(
            "SELECT id FROM categories WHERE type='movie'").fetchone()['id']), [])

    def test_series_off_shelf_lists_aired_episodes(self):
        self.app.tmdb_meta._fetch = Transport(TMDBMetadataTests().series_routes())
        meta = self.app.title_meta('series', 'tmdb:82728')
        self.assertEqual(meta['name'], 'Bluey')
        self.assertEqual([v['id'] for v in meta['videos']], ['tmdb:82728:0:1', 'tmdb:82728:1:1', 'tmdb:82728:1:2'])

    def test_unknown_and_failing_ids_answer_none_without_raising(self):
        self.app.tmdb_meta._fetch = Transport({})
        self.assertIsNone(self.app.title_meta('movie', 'tmdb:999'))
        self.assertIsNone(self.app.title_meta('movie', 'kitsu:1'))
        self.app.tmdb_meta._fetch = Transport({'/find/tt1234567': TMDBError('TMDB request failed')})
        self.assertIsNone(self.app.title_meta('movie', 'tt1234567'))
        self.assertEqual(self.app.metadata_errors, 1)

    def test_confirmed_title_is_served_from_the_index_first(self):
        self.confirm_movie('tt0479952', name='Indexed name')
        self.app.tmdb_meta._fetch = Transport({})
        self.assertEqual(self.app.title_meta('movie', 'tt0479952')['name'], 'Indexed name')


if __name__ == '__main__':
    unittest.main()
