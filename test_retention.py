"""Run with `python -m unittest test_retention` (requires httpx)."""
import importlib.util
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient


class RetentionTest(unittest.TestCase):
    def test_ack_restart_and_expiry(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(
            os.environ, BRIDGE_DATA_DIR=root, BRIDGE_MEMBERS='leo,mimi',
            BRIDGE_ADMINS='', KEY_LEO='sender', KEY_MIMI='reader',
        ):
            def load():
                spec = importlib.util.spec_from_file_location(
                    'bridge_test', Path(__file__).with_name('app.py'))
                bridge = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(bridge)
                self.assertEqual(bridge.DB_PATH, Path(root) / 'bridge.db')
                return bridge

            bridge = load()
            reader = {'Authorization': 'Bearer reader'}
            with TestClient(bridge.app, headers=reader) as client:
                ids = [client.post('/v1/send', headers={'Authorization': 'Bearer sender'},
                                   json={'from': 'leo', 'to': 'mimi', 'text': text}).json()['id']
                       for text in ('expired', 'boundary', 'unread')]
                self.assertEqual(client.get('/v1/inbox').json()['count'], 3)
                self.assertEqual(client.post('/v1/ack', json={'ids': ids[:2]}).json()['acked'], ids[:2])
                self.assertEqual(client.get('/v1/history').json()['count'], 3)
                self.assertEqual(client.get('/v1/inbox').json()['messages'][0]['id'], ids[2])
            now = time.time()
            cutoff = now - 30 * 86400
            with bridge._db:
                bridge._db.executemany('UPDATE messages SET created_at=? WHERE id=?',
                                       zip((cutoff - 1, cutoff, cutoff + 1), ids))
            bridge._db.close()

            with patch('time.time', return_value=now):
                bridge = load()
                with TestClient(bridge.app, headers=reader) as client:
                    page = client.get('/v1/history?limit=1').json()
                    self.assertEqual(page['next'], ids[1])
                    self.assertEqual(client.get('/v1/history', params={'after': page['next']}).json()['next'], ids[2])
                    self.assertEqual([m['id'] for m in client.get('/v1/inbox').json()['messages']], ids[2:])
                    self.assertEqual(bridge._db.execute('SELECT id FROM messages ORDER BY id').fetchall(),
                                     [(ids[1],), (ids[2],)])
                    self.assertEqual(bridge._db.execute('SELECT message_id FROM acks').fetchall(), [(ids[1],)])
                bridge._db.close()
