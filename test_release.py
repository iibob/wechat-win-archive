import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import requests

import 微信安装包发布 as publisher


def response(data, status=200):
    result = requests.Response()
    result.status_code = status
    result._content = json.dumps(data).encode()
    return result


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'WeChatWin_4.2.2.8.exe'
        self.path.write_bytes(b'installer')
        self.sha = hashlib.sha256(self.path.read_bytes()).hexdigest()
        self.asset = dict(id=7, name=self.path.name, state='uploaded',
                          size=9, digest=f'sha256:{self.sha}')
        self.draft = dict(tag_name='v4.2.2.8', name=self.path.stem, draft=True,
                          prerelease=False, body=f'SHA256：{self.sha}', assets=[],
                          url='https://api.github.com/releases/1',
                          upload_url='https://uploads.github.com/assets{?name,label}')
        self.ready = dict(self.draft, assets=[self.asset])
        mock = patch.object(requests.Session, 'request')
        self.request = mock.start()
        self.addCleanup(mock.stop)
        sleep = patch.object(publisher.time, 'sleep')
        sleep.start()
        self.addCleanup(sleep.stop)

    def run_release(self, *responses):
        self.request.side_effect = responses
        publisher.create_release_and_upload_file(
            self.path, '4.2.2.8', self.path.stem, self.sha, 'test-token'
        )

    def methods(self):
        return [call.args[0].upper() for call in self.request.call_args_list]

    def test_publish_only_after_upload_and_readback(self):
        self.run_release(response([]), response(self.draft, 201), response(self.asset, 201),
                         response(self.ready), response(dict(self.ready, draft=False)))
        self.assertEqual(self.methods(), ['GET', 'POST', 'POST', 'GET', 'PATCH'])
        _, create, upload, _, publish = self.request.call_args_list
        self.assertIs(create.kwargs['json']['draft'], True)
        self.assertEqual(upload.kwargs['params'], {'name': self.path.name})
        self.assertEqual(publish.kwargs['json'], {'draft': False})

    def test_repeated_failure_keeps_draft(self):
        with self.assertRaises(requests.HTTPError):
            self.run_release(response([]), response(self.draft, 201),
                             response({}, 502), response(self.draft), response({}, 503),
                             response(self.draft), response({}, 502))
        self.assertEqual(self.methods(), ['GET', 'POST', 'POST', 'GET', 'POST', 'GET', 'POST'])

    def test_timeout_after_server_received_file(self):
        self.run_release(response([self.draft]), requests.Timeout(), response(self.ready),
                         response(self.ready), response(dict(self.ready, draft=False)))
        self.assertEqual(self.methods(), ['GET', 'POST', 'GET', 'GET', 'PATCH'])

    def test_resume_draft_without_duplicate_upload(self):
        first = response([])
        first.headers['Link'] = '<https://api.github.com/releases?page=2>; rel="next"'
        self.run_release(first, response([self.ready]), response(self.ready),
                         response(dict(self.ready, draft=False)))
        self.assertEqual(self.methods(), ['GET', 'GET', 'GET', 'PATCH'])

    def test_only_empty_starter_is_removed(self):
        empty = dict(self.asset, size=0, state='starter', url='https://api.github.com/assets/7')
        self.run_release(response([dict(self.draft, assets=[empty])]), response(None, 204),
                         response(self.asset, 201), response(self.ready), response({'draft': False}))
        self.assertEqual(self.methods(), ['GET', 'DELETE', 'POST', 'GET', 'PATCH'])

    def test_bad_asset_never_published(self):
        for change in [dict(name='wrong.exe'), dict(size=0), dict(state='starter'),
                       dict(digest=None), dict(digest='sha256:wrong')]:
            with self.subTest(change), self.assertRaises(RuntimeError):
                self.run_release(response([self.draft]), response(dict(self.asset, **change), 201))
        self.assertNotIn('PATCH', self.methods())

    def test_asset_missing_on_readback(self):
        with self.assertRaises(RuntimeError):
            self.run_release(response([self.draft]), response(self.asset, 201), response(self.draft))
        self.assertNotIn('PATCH', self.methods())

    def test_existing_public_release_unchanged(self):
        self.run_release(response([dict(self.ready, draft=False)]))
        with self.assertRaises(RuntimeError):
            self.run_release(response([dict(self.draft, draft=False)]))
        self.assertEqual(self.methods(), ['GET', 'GET'])

    def test_local_hash_mismatch(self):
        self.path.write_bytes(b'changed')
        with self.assertRaises(ValueError):
            self.run_release()
        self.request.assert_not_called()

    def test_nonempty_conflict_is_preserved(self):
        conflict = dict(self.asset, digest='sha256:different')
        with self.assertRaises(RuntimeError):
            self.run_release(response([dict(self.draft, assets=[conflict])]))
        self.assertEqual(self.methods(), ['GET'])

    def test_no_retry_for_permission_failure(self):
        with self.assertRaises(requests.HTTPError):
            self.run_release(response([self.draft]), response({}, 403))
        self.assertEqual(self.methods(), ['GET', 'POST'])

    def test_draft_changed_during_upload(self):
        with self.assertRaises(RuntimeError):
            self.run_release(response([self.draft]), response(self.asset, 201),
                             response(dict(self.ready, tag_name='v0')))
        self.assertNotIn('PATCH', self.methods())

    def test_publish_failure_is_reported(self):
        with self.assertRaises(requests.HTTPError):
            self.run_release(response([self.ready]), response(self.ready), response({}, 500))
        self.assertEqual(self.methods(), ['GET', 'GET', 'PATCH'])
