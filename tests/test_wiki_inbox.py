import json
import os
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from news2douyin.server.wiki_inbox import Inbox, register


class TestInbox(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {'NEWS2DOUYIN_WIKI_AGENT_ROOT':''})
        env.start()
        self.addCleanup(env.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.app = FastAPI()
        register(self.app, self.root, lambda *a, **k:'page')
        self.box = self.app.state.wiki_inbox
        self.box.scan()
        self.source = self.box.source
        self.http = TestClient(self.app)
        self.addCleanup(self.http.close)

    def rows(self):
        return self.http.get('/api/wiki/inbox').json()['rows']

    def output(self, job):
        folder=self.root/'wiki'
        folder.mkdir(exist_ok=True)
        (folder/'topic.md').write_text('# Topic')
        (job/'result.json').write_text(json.dumps({'job_id':job.name,'pages':['topic.md']}))

    def test_receipt_requires_existing_markdown(self):
        (self.source/'file.zip').touch()
        job=self.box.jobs/self.submit(self.ready()).json()['id']
        (job/'report.md').write_text('Done')
        self.assertEqual(self.rows()[0]['state'],'reported')
        self.output(job)
        self.assertEqual(self.rows()[0]['state'],'done')
        self.assertEqual(self.box.details(self.rows()[0]['key'])[0]['pages'][0]['title'],'Topic')
        (job/'report.md').write_text('   ')
        self.assertEqual(self.rows()[0]['state'],'reported')
        (job/'report.md').write_text('Done')
        for bad in (json.dumps({'job_id':job.name,'pages':['topic.md','topic.md']}),'{}','-','{"job_id":"wrong","pages":["topic.md"]}',json.dumps({
            'job_id':job.name,'pages':['../wiki/topic.md']})):
            (job/'result.json').write_text(bad)
            self.assertEqual(self.rows()[0]['state'],'reported')
        self.output(job)
        (self.root/'wiki'/'topic.md').write_text('')
        self.assertEqual(self.rows()[0]['state'],'reported')
        self.output(job)
        os.utime(self.root/'wiki'/'topic.md',(100000,100000))
        self.assertEqual(self.rows()[0]['state'],'reported')

    def ready(self):
        self.box.scan()
        self.box.scan()
        return self.rows()[0]

    def submit(self, item, headers=None):
        return self.http.post('/api/wiki/inbox/'+item['key']+'/start',
                              params=dict(revision=item['revision'],previous=item['last']),
                              headers=headers or {'X-Wiki-Action':'start'})

    def test_auto_discovery(self):
        self.box.interval = .025
        self.box.start()
        try:
            (self.source/'new.pdf').write_bytes(b'data')
            for _ in range(50):
                if self.rows() and self.rows()[0]['state']=='ready':
                    break
                time.sleep(.025)
            self.assertEqual(self.rows()[0]['state'],'ready')
            self.assertEqual(list(self.box.jobs.iterdir()), [])
        finally:
            self.box.stop()

    def test_group_one_folder_and_metadata_only(self):
        p = self.source/'a'/'b'
        p.mkdir(parents=True)
        for i in range(200):
            (p/str(i)).touch()
        large=20*1024**3 if os.name=='posix' else 1024**2
        with (self.source/'large.bin').open('wb') as out:
            out.truncate(large)
        with patch.object(Path,'open',side_effect=AssertionError('payload read')):
            self.box.scan()
            self.assertEqual(len(self.rows()), 2)
            self.assertTrue(all(x['state']=='checking' for x in self.rows()))
            self.box.scan()
            records = {r['name']:r for r in self.rows()}
            self.assertEqual(records['a']['count'],200)
            self.assertEqual(records['large.bin']['size'],large)

    def test_refuse_changing_file_and_cross_origin(self):
        f=self.source/'file.zip'
        f.write_bytes(b'123')
        self.box.scan()
        self.assertEqual(self.submit(self.rows()[0]).status_code,409)
        item=self.ready()
        self.assertEqual(self.submit(item, {'Origin':'https://example.net','X-Wiki-Action':'start'}).status_code,403)
        f.write_bytes(b'1234')
        self.assertEqual(self.submit(item).status_code,409)
        self.assertEqual(list(self.box.jobs.iterdir()),[])

    def test_idempotent_resubmit_and_review(self):
        name='名 [1].md'
        (self.source/name).write_text('input')
        row=self.ready()
        with ThreadPoolExecutor(4) as pool:
            result=list(pool.map(lambda _:self.box.submit(row['key'],row['revision'],''),range(4)))
        self.assertEqual(len(set(result)),1)
        self.assertEqual(self.rows()[0]['state'],'queued')
        job=self.box.jobs/result[0][0]
        (job/'running.json').write_text('{}')
        self.assertEqual(self.rows()[0]['state'],'running')
        (job/'review.md').write_text('A or B')
        self.output(job)
        (job/'report.md').write_text('Done')
        self.assertEqual(self.rows()[0]['state'],'review')
        (job/'review.md').rename(job/'resolved.md')
        self.assertEqual(self.rows()[0]['state'],'done')
        updated=Inbox(self.root)
        updated.scan()
        updated.scan()
        self.assertEqual(updated.listing()['rows'][0]['state'],'done')
        (self.source/name).unlink()
        self.box.scan()
        self.assertEqual(self.rows()[0]['state'],'missing')
        detail=self.http.get('/api/wiki/inbox/'+row['key']+'/history').json()
        self.assertEqual(detail[0]['report'],'Done')

    def test_retry_and_update(self):
        path=self.source/'file'
        path.write_text('v1')
        first=self.submit(self.ready()).json()['id']
        (self.box.jobs/first/'error.md').write_text('failed')
        last=self.rows()[0]
        self.assertEqual(last['state'],'failed')
        second=self.submit(last).json()['id']
        self.output(self.box.jobs/second)
        (self.box.jobs/second/'report.md').write_text('done')
        self.assertEqual(self.rows()[0]['state'],'done')
        path.write_text('changed')
        item=self.ready()
        self.assertEqual(item['state'],'updated')
        self.assertEqual(self.submit(item).status_code,202)
        self.assertEqual(self.rows()[0]['history'],3)

    def test_no_link_or_nested_escape(self):
        outside=self.root/'outside'
        outside.write_text('unrelated')
        try:
            (self.source/'evil').symlink_to(outside)
        except OSError:
            self.skipTest('no symlinks')
        (self.source/'safe').mkdir()
        (self.source/'safe'/'file').touch()
        (self.source/'safe'/'escape').symlink_to(self.root, target_is_directory=True)
        row=self.ready()
        self.assertEqual(len(self.rows()),1)
        self.assertEqual(row['skipped'],1)
        job=self.box.jobs/self.submit(row).json()['id']
        (job/'report.md').symlink_to(outside)
        self.assertEqual(self.box.details(row['key'])[0]['report'],'')
        self.assertEqual(self.rows()[0]['state'],'queued')

    def test_unconfirmed_handoff_must_not_look_done_or_repeat(self):
        from news2douyin.research.rundesk import RemoteError
        self.box.agent_root='/shared'
        (self.source/'one').touch()
        (self.root/'research').mkdir()
        (self.root/'research'/'settings.json').write_text(
            '{"instance_id":"i","workspace_id":"w","rundesk_url":"http://127.0.0.1"}')
        with patch('news2douyin.research.rundesk.require_v1',return_value={}), \
                patch('news2douyin.research.rundesk.submit_once') as submit:
            submit.side_effect=[dict(id='s',instanceId='i',workspaceId='w'),
                                RemoteError('timeout',uncertain=True)]
            item=self.ready()
            first=self.submit(item).json()['id']
            self.assertEqual(self.submit(item).json()['id'],first)
            self.assertEqual(submit.call_count,2)
        self.assertEqual(self.rows()[0]['state'],'uncertain')
        job=self.box.jobs/first
        self.output(job)
        (job/'report.md').write_text('Done')
        self.assertEqual(self.rows()[0]['state'],'done')
        self.assertEqual(self.box.details(item['key'])[0]['error'],'')

    def test_new_copy_during_handoff(self):
        f=self.source/'one.zip'
        f.write_text('v1')
        j=self.submit(self.ready()).json()['id']
        f.write_text('v2 updated')
        self.assertEqual(self.ready()['state'],'queued')
        self.assertEqual(self.ready()['action'],'')
        (self.box.jobs/j/'report.md').write_text('First run')
        self.assertEqual(self.rows()[0]['state'],'updated')

    def test_rundesk_handoff(self):
        self.box.agent_root='/shared'
        (self.source/'t.pdf').write_text('payload-should-not-be-sent')
        (self.root/'research').mkdir()
        (self.root/'research'/'settings.json').write_text(
            '{"instance_id":"i","workspace_id":"w","rundesk_url":"http://127.0.0.1"}')
        def ask(method,path,payload=None,**kw):
            from news2douyin.research.rundesk import RemoteError
            if path=='/meta':
                return {'apiVersions':['v1'],'capabilities':['api-v1','idempotency','configuration-summary']}
            if path.startswith('/requests/'):
                raise RemoteError('new',status=404,code='request_not_found')
            if path=='/sessions':
                return {'id':'s','workspaceId':'w','instanceId':'i'}
            self.assertEqual(path,'/sessions/s/turns')
            self.assertEqual(payload['files'],[])
            self.assertIn('/shared/wiki-jobs/',payload['text'])
            self.assertNotIn('payload-should-not-be-sent',str(payload))
            return {'id':'s','runId':'r'}
        with patch('news2douyin.research.rundesk.RunDeskClient') as client:
            client.return_value.request.side_effect=ask
            item=self.ready()
            result=self.submit(item)
            self.assertEqual(result.status_code,202)
            self.assertEqual(self.rows()[0]['state'],'running')
            self.submit(item)
            self.assertEqual(client.call_count,1)
        job=self.box.jobs/result.json()['id']
        self.output(job)
        (job/'report.md').write_text('imported')
        self.assertEqual(self.rows()[0]['state'],'done')


if __name__=='__main__':
    unittest.main()
