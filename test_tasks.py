"""Task state machine / chain limits / kill-switch / master routing.

Run: python -m unittest test_tasks  (requires httpx)
"""
import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

ENV = dict(
    BRIDGE_MEMBERS='leo,alice,bob,carol', BRIDGE_ADMINS='leo',
    KEY_LEO='k-leo', KEY_ALICE='k-alice', KEY_BOB='k-bob',
    KEY_CAROL='k-carol', BRIDGE_MASTER='alice',
    BRIDGE_MASTER_ROUTING='1',
    BRIDGE_TASK_DEPTH_SOFT='2', BRIDGE_TASK_DEPTH_HARD='3',
    BRIDGE_TASK_FORWARD_SOFT='2', BRIDGE_TASK_FORWARD_HARD='4',
)
H = {m: {'Authorization': f'Bearer k-{m}'} for m in
     ('leo', 'alice', 'bob', 'carol')}


def load(root):
    spec = importlib.util.spec_from_file_location(
        'bridge_tasks', Path(__file__).with_name('app.py'))
    bridge = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bridge)
    return bridge


class TaskTest(unittest.TestCase):
    def test_all(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(
                os.environ, BRIDGE_DATA_DIR=root, **ENV):
            bridge = load(root)
            with TestClient(bridge.app) as c:
                # legacy endpoints still work
                r = c.post('/v1/send', headers=H['leo'], json={
                    'from': 'leo', 'to': 'bob', 'text': 'hi'})
                self.assertEqual(r.status_code, 200)
                self.assertEqual(
                    c.get('/v1/inbox', headers=H['bob']).json()['count'], 1)
                self.assertGreaterEqual(
                    c.get('/v1/history', headers=H['bob']).json()['count'], 1)
                # master routing: group w/o @ wakes only alice (master)
                c.post('/v1/send', headers=H['leo'], json={
                    'from': 'leo', 'to': 'group', 'text': 'group hello'})
                self.assertTrue(any('group hello' in m['text'] for m in
                    c.get('/v1/inbox', headers=H['alice']).json()['messages']))
                self.assertFalse(any('group hello' in m['text'] for m in
                    c.get('/v1/inbox', headers=H['bob']).json()['messages']))
                # @bob wakes bob, not carol; history still has it for carol
                c.post('/v1/send', headers=H['leo'], json={
                    'from': 'leo', 'to': 'group', 'text': '@bob look'})
                self.assertTrue(any('@bob' in m['text'] for m in
                    c.get('/v1/inbox', headers=H['bob']).json()['messages']))
                self.assertFalse(any('@bob' in m['text'] for m in
                    c.get('/v1/inbox', headers=H['carol']).json()['messages']))
                self.assertTrue(any('@bob' in m['text'] for m in
                    c.get('/v1/history', headers=H['carol']).json()['messages']))

                # task create + receipt + state flow
                r = c.post('/v1/tasks', headers=H['leo'],
                           json={'to': 'bob', 'text': 'do thing'})
                self.assertEqual(r.status_code, 201)
                tid = r.json()['task']['id']
                self.assertEqual(r.json()['task']['status'], 'working')
                self.assertTrue(any(tid in m['text'] for m in
                    c.get('/v1/inbox', headers=H['bob']).json()['messages']))
                # unrelated member cannot see or change it
                self.assertEqual(c.get(f'/v1/tasks/{tid}',
                                       headers=H['carol']).status_code, 403)
                self.assertEqual(c.post(
                    f'/v1/tasks/{tid}/status', headers=H['carol'],
                    json={'status': 'completed'}).status_code, 403)
                for st in ('input_required', 'working', 'completed'):
                    r = c.post(f'/v1/tasks/{tid}/status', headers=H['bob'],
                               json={'status': st, 'note': 'n'})
                    self.assertEqual(r.json()['task']['status'], st)
                # terminal cannot be left; creator got receipts
                self.assertEqual(c.post(
                    f'/v1/tasks/{tid}/status', headers=H['bob'],
                    json={'status': 'working'}).status_code, 409)
                self.assertTrue(any('completed' in m['text'] for m in
                    c.get('/v1/inbox', headers=H['leo']).json()['messages']))
                self.assertEqual(len(c.get(
                    f'/v1/tasks/{tid}', headers=H['leo']
                ).json()['task']['events']), 4)

                # chain: depth soft=2 hard=3
                parent, warns = None, []
                for i in range(3):
                    r = c.post('/v1/tasks', headers=H['alice'], json={
                        'to': 'bob', 'text': f'chain {i}',
                        **({'parent_id': parent} if parent else {})})
                    self.assertEqual(r.status_code, 201, r.text)
                    warns.append(r.json()['chain_warning'])
                    parent = r.json()['task']['id']
                self.assertEqual(warns, [False, False, True])
                r = c.post('/v1/tasks', headers=H['alice'], json={
                    'to': 'bob', 'text': 'too deep', 'parent_id': parent})
                self.assertEqual(r.status_code, 429)
                self.assertEqual(r.json()['error'], 'chain_limit_exceeded')

                # kill-switch: admin only, cancels all active
                self.assertEqual(c.post('/v1/tasks/kill-switch',
                                        headers=H['bob']).status_code, 403)
                r = c.post('/v1/tasks/kill-switch', headers=H['leo'])
                self.assertEqual(r.json()['count'], 3)
                active = c.get('/v1/tasks?status=working',
                               headers=H['leo']).json()
                self.assertEqual(active['total'], 0)
                done = c.get(f'/v1/tasks/{tid}', headers=H['leo']).json()
                self.assertEqual(done['task']['status'], 'completed')
            bridge._db.close()
            # persistence across restart
            bridge = load(root)
            with TestClient(bridge.app) as c:
                tasks = c.get('/v1/tasks', headers=H['leo']).json()
                self.assertEqual(tasks['total'], 4)
                self.assertEqual(c.get('/health').json()['tasks'], 4)
            bridge._db.close()
