import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch
import httpx
import main as m


class Video(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.bot = AsyncMock()
        self.bot.get_file.return_value.download_as_bytearray.return_value = b"\xff\xd8abc"
        self.msg = NS(reply_text=AsyncMock(), photo=[], text="", caption=None)
        self.u = NS(effective_user=NS(id=123), effective_chat=NS(type="private", id=123),
                    message=self.msg, callback_query=NS(answer=AsyncMock(), message=self.msg))
        self.tasks = []
        self.c = NS(user_data={}, bot=self.bot, application=NS(create_task=self.tasks.append))
        self.posts = []
        self.rate = "0.03"
        self.timeout = False
        self.link = m.API_BASE + "/videos/job/content"
        client = httpx.AsyncClient
        for p in (patch.object(m, "ADMIN_ID", 123), patch.object(m, "DB_PATH", Path(tmp.name)/"test.db"),
                  patch.object(m, "configured_key", return_value="fake"),
                  patch.object(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(self.request), **kw))):
            p.start()
            self.addCleanup(p.stop)

    def request(self, req):
        if req.url.path.endswith("/models"):
            data = dict(data=[dict(id="google/veo-3.1-lite", supported_resolutions=["720p"],
                        supported_durations=[4,6,8], supported_frame_images=["first_frame","last_frame"],
                        pricing_skus=dict(duration_seconds_without_audio_720p=self.rate))])
        elif req.method == "POST":
            self.posts.append(json.loads(req.content))
            if self.timeout:
                raise httpx.ReadTimeout("timeout")
            data = dict(id="job", polling_url=m.API_BASE+"/videos/job")
        elif req.url.path.endswith("/content"):
            return httpx.Response(200, content=b"video")
        else:
            data = dict(status="completed", unsigned_urls=[self.link], usage=dict(cost=0.12))
        return httpx.Response(200, json=data)

    async def click(self, i):
        self.u.callback_query.data = "vid:"+self.c.user_data["video"]["nonce"]+":"+str(i)
        await m.video_choice(self.u,self.c)

    async def draft(self, n=0):
        await m.video_start(self.u,self.c)
        for i in [0,0,n]:
            await self.click(i)
        for i in range(n):
            self.msg.photo = [NS(file_id=str(i),file_size=10)]
            await m.video_input(self.u,self.c)
        self.msg.photo = []
        self.msg.text = "test"
        await m.handle_text(self.u,self.c)
        self.assertIn("$0.12", self.msg.reply_text.call_args.args[0])
        self.assertFalse(self.posts)

    async def submit(self):
        await self.click(0)
        await m.video_choice(self.u,self.c)
        self.assertEqual(len(self.tasks),1)
        await self.tasks.pop()

    async def test_frames_and_duplicate(self):
        await self.draft(2)
        await self.submit()
        self.assertEqual(len(self.posts),1)
        self.assertEqual([x["frame_type"] for x in self.posts[0]["frame_images"]],["first_frame","last_frame"])
        self.bot.send_video.assert_awaited_once()
        self.assertEqual(self.bot.send_video.call_args.args[0],123)
        self.assertFalse(m.get_setting(m.VIDEO_JOB))

    async def test_access(self):
        for uid, chat in [(12,"private"),(123,"group")]:
            self.u.effective_user.id=uid
            self.u.effective_chat.type=chat
            await m.video_start(self.u,self.c)
            await m.video_choice(self.u,self.c)
        self.assertFalse(self.c.user_data)
        self.msg.reply_text.assert_not_called()

    async def test_timeout(self):
        await self.draft()
        self.timeout=True
        await self.submit()
        await m.video_start(self.u,self.c)
        self.assertEqual(m.get_setting(m.VIDEO_JOB),"pending")
        self.assertEqual(len(self.posts),1)

    async def test_reprice(self):
        await self.draft(1)
        self.rate="0.08"
        await self.submit()
        self.assertFalse(self.posts)

    async def test_resume(self):
        await self.draft()
        self.link="https://example.org/content"
        await self.submit()
        self.bot.send_video.assert_not_called()
        self.link=m.API_BASE+"/videos/job/content"
        await m.video_start(self.u,self.c)
        await self.click(0)
        await self.tasks.pop()
        self.bot.send_video.assert_awaited_once()
        self.assertEqual(len(self.posts),1)

    async def test_cancel(self):
        await self.draft()
        await self.click("cancel")
        self.assertFalse(self.tasks)
        self.assertNotIn("video",self.c.user_data)


    def test_wan_and_variable_prices(self):
        spec = m.video_spec(dict(id="alibaba/happywan", supported_resolutions=["720p"],
            supported_durations=list(range(2,46)), pricing_skus={"duration_seconds_720p":"0.10"}))
        self.assertIn(40,spec["durations"])
        self.assertNotIn(50,spec["durations"])
        self.assertEqual(m.video_quote(spec,40),"$4.00")
        spec = m.video_spec(dict(id="test/token", pricing_skus={"video_tokens":"0.00001"}))
        self.assertIn("неизвестен",m.video_quote(spec,30))

    def test_regional_hosts(self):
        for host in ("eu.openrouter.ai","us.openrouter.ai","openrouter.ai"):
            self.assertEqual(m.video_url(f"https://{host}/api/v1/videos/job").host, host)
        for host in ("openrouter.ai.example.org","openrouter.ai:8443","example.org@openrouter.ai"):
            with self.assertRaises(m.BotError):
                m.video_url(f"https://{host}/api/v1/videos/job")
