"""Changing only the order of accepted streams must keep confirmations."""
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from server import App, policy_fingerprint

STRICT = {'enabled': True, 'expression': "cached(service(streams, 'torbox'))"}
DUAL = {'enabled': True, 'score': 2000,
        'expression': "/* RU+EN */ language(language(streams, 'Russian'), 'English')"}


class OrderingPolicyTests(unittest.TestCase):
    def base(self, **extra):
        return {'excludeUncached': True, 'requiredStreamExpressions': [STRICT],
                'preferredLanguages': ['Russian', 'English'], **extra}

    def test_ordering_settings_do_not_change_the_policy(self):
        base = self.base()
        for change in ({'preferredLanguages': ['English', 'Russian']},
                       {'rankedStreamExpressions': [DUAL]},
                       {'preferredStreamExpressions': [{'enabled': True, 'expression': "indexer(streams, 'Rutor')"}]},
                       {'rankedRegexPatterns': [{'pattern': 'AMZN', 'score': 10}]}):
            self.assertEqual(policy_fingerprint(base), policy_fingerprint(dict(base, **change)), change)

    def test_filtering_settings_still_change_the_policy(self):
        base = self.base()
        self.assertNotEqual(policy_fingerprint(base), policy_fingerprint(dict(base, excludedQualities=['CAM'])))
        self.assertNotEqual(policy_fingerprint(base), policy_fingerprint(dict(base, excludeUncached=False)))

    def test_order_counts_when_a_filter_reads_scores_or_positions(self):
        for expression in ("slice(streams, 0, 3)", "seScore(streams, 100)", "rseMatched(streams, 'x')"):
            base = self.base(excludedStreamExpressions=[{'enabled': True, 'expression': expression}])
            self.assertNotEqual(policy_fingerprint(base),
                                policy_fingerprint(dict(base, rankedStreamExpressions=[DUAL])), expression)

    def test_legacy_hash_is_adopted_without_resetting_confirmations(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        options = {'aiostreams_url': 'http://aio.invalid', 'active_uuid': 'active', 'active_password': 'p',
                   'stremio_uuid': 'active', 'stremio_encrypted_password': 'e',
                   'catalog_uuid': 'source', 'catalog_encrypted_password': 'e'}
        app = App(options, temp.name + '/db')
        self.addCleanup(app.store.db.close)
        config = self.base(rankedStreamExpressions=[DUAL])
        app.request = lambda *a, **k: {'data': {'userData': config}}
        app.upstream_catalogs = lambda: [{'id': 'movies', 'type': 'movie', 'name': 'Movies', 'extra': [{'name': 'skip'}]}]
        app.synchronize()
        cat = app.store.db.execute('SELECT * FROM categories').fetchone()
        app.store.add_page(cat, [{'id': 'tt0000010', 'name': 'X'}], 0, 10)
        app.store.record('movie', 'tt0000010', 'tt0000010', 'available', 1, time.time())
        app.store.setting('policy', policy_fingerprint(config, legacy=True))  # As stored by 0.12.0.
        app.synchronize()
        self.assertEqual(app.store.setting('policy'), policy_fingerprint(config))
        self.assertTrue(app.store.visible('movie', 'tt0000010', time.time()))
        # A later ordering-only change keeps the confirmation too.
        config['rankedStreamExpressions'] = []
        app.synchronize()
        self.assertTrue(app.store.visible('movie', 'tt0000010', time.time()))
        # A real policy change still resets it.
        config['excludedQualities'] = ['CAM']
        app.synchronize()
        self.assertFalse(app.store.visible('movie', 'tt0000010', time.time()))


class PackagedVersionTests(unittest.TestCase):
    def test_app_version_matches_the_packaged_version(self):
        import server
        with open(os.path.join(os.path.dirname(os.path.dirname(__file__)), 'config.yaml')) as handle:
            self.assertIn('version: "%s"' % server.APP_VERSION, handle.read())


if __name__ == '__main__':
    unittest.main()
