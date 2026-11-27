import base64
from io import BytesIO
import os
import tempfile
import unittest
from unittest.mock import patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from PIL import Image
from meme_generator import account
from meme_generator.features import content_safety as safety, studio, recommend, livegif, export


def picture(color='gold'):
    out = BytesIO()
    Image.new('RGB', (48, 32), color).save(out, 'PNG')
    return out.getvalue()


class ContentSafetyTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.enter = self.add_patch
        self.enter(patch.dict(os.environ, {'GENSTICKER_STATE_DIR': work.name, 'WX_APPID':'test', 'WX_APP_SECRET':'test'}))
        self.enter(patch.dict(safety._passes, clear=True))
        self.enter(patch.dict(safety._token, {'value':'', 'expires':0}))
        db = account.connection()
        with db:
            db.execute("INSERT INTO users (id,openid,name) VALUES ('tester','fake-openid','before')")
        db.close()
        app = FastAPI()
        for router in (safety.router, studio.router, account.router, recommend.router, livegif.router, export.router):
            app.include_router(router)
        app.dependency_overrides[account.current_user] = lambda: {'id':'tester'}
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def add_patch(self, change):
        value=change.start()
        self.addCleanup(change.stop)
        return value

    def test_provider_requires_explicit_pass(self):
        http = self.enter(patch.object(safety.httpx, 'Client')).return_value.__enter__.return_value
        for response,status in (({'errcode':87014},422),({'errcode':0,'result':{'suggest':'review'}},422),
                                ({'errcode':0,'result':{'suggest':'risky'}},422),({'errcode':0},503),
                                ({'errcode':48001},503),({},503)):
            http.post.return_value.json.side_effect = [{'access_token':'ephemeral','expires_in':7200},response]
            safety._token['expires']=0
            with self.assertRaises(HTTPException) as caught:
                safety.check_text(['测试'], {'id':'tester'})
            self.assertEqual((caught.exception.status_code,caught.exception.detail),
                             (status,safety.VIOLATION if status==422 else safety.UNAVAILABLE))
        http.post.return_value.json.side_effect=[{'errcode':42001},{'access_token':'fresh','expires_in':7200},{'errcode':0,'result':{'suggest':'pass'}}]
        safety.check_text(['测试'], {'id':'tester'})
        args=http.post.call_args.kwargs['json']
        self.assertEqual((args['openid'],args['scene'],args['version']),('fake-openid',4,2))
        count=http.post.call_count
        safety.check_text(['测试'], {'id':'tester'})
        self.assertEqual(http.post.call_count,count)

    def test_upload_failure_before_storage_quota_or_publication(self):
        raw=picture()
        encoded=base64.b64encode(raw).decode()
        with patch.object(safety,'_check',side_effect=HTTPException(422,safety.VIOLATION)):
            replies=[
                self.client.post('/content/image',files={'file':('a.png',raw)}),
                self.client.post('/recommend/assets',files={'file':('a.png',raw)}),
                self.client.post('/recommend/subjects/detect',files={'file':('a.png',raw)}),
                self.client.post('/studio/templates/ai',json={'image':encoded,'rights_attested':True,'idempotency_key':'upload-test'}),
                self.client.put('/account/profile',json={'name':'changed','avatar':encoded}),
                self.client.post('/images/wechat-export',json={'image':encoded}),
            ]
        for reply in replies:
            self.assertEqual((reply.status_code,reply.json().get('detail')),(422,safety.VIOLATION),reply.text)
        db=studio.init()
        try:
            self.assertEqual(db.execute('SELECT count(*) FROM studio_ai_daily').fetchone()[0],0)
            self.assertEqual(db.execute('SELECT count(*) FROM studio_templates').fetchone()[0],0)
            self.assertEqual(db.execute('SELECT count(*) FROM assets').fetchone()[0],0)
        finally: db.close()
        db=account.connection()
        try:self.assertEqual(account.profile('tester',db)['name'],'before')
        finally:db.close()

    def test_animation_includes_final_frame(self):
        out=BytesIO()
        frames=[Image.new('RGB',(32,32),(i*30,0,0)) for i in range(7)]
        frames[0].save(out,'GIF',save_all=True,append_images=frames[1:],duration=100)
        batches=[]
        def check(im):batches.append(im.copy())
        with patch.object(safety,'_check_frame',side_effect=check):safety.check_image(out.getvalue())
        self.assertEqual(len(batches),2)
        self.assertEqual(batches[-1].getpixel((1,1)),(180,0,0))

    def test_invalid_session_and_provider_outage_block(self):
        r=self.client.post('/content/text',json={'texts':['测试']})
        self.assertEqual(r.status_code,401)
        raw=picture()
        with patch.dict(os.environ,{'WX_APP_SECRET':''}):
            r=self.client.post('/content/image',files={'file':('a.png',raw)})
            self.assertEqual((r.status_code,r.json()['detail']),(503,safety.UNAVAILABLE))
        with patch.object(safety,'_check'):
            self.assertEqual(self.client.post('/content/image',files={'file':('a.png',raw)}).status_code,204)
