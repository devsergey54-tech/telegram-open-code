import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

import main as m


class AccessTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.token = "local-test-" + "x" * 36
        self.enterContext(patch.multiple(
            m, ADMIN_ID=123, PANEL_TOKEN=self.token, DB_PATH=Path(tmp) / "settings.db",
            model_catalog=AsyncMock(return_value={}), openrouter=AsyncMock(
                side_effect=AssertionError("Unexpected network call")
            ),
        ))
        self.bot = NS(id=42, get_chat_member=AsyncMock(return_value=NS(status="member")),
                      get_chat_administrators=AsyncMock(return_value=[]))
        self.ctx = NS(bot=self.bot, args=["new"], user_data={})
        self.update = NS(
            effective_chat=NS(id=-10, type="supergroup"),
            effective_user=NS(id=123, is_bot=False),
            message=NS(text="/ask test", sender_chat=None, reply_text=AsyncMock()),
            callback_query=NS(data="admin:prompt", answer=AsyncMock()),
        )

    async def test_private_owner_settings(self):
        for uid, chat in ((123, "group"), (456, "private")):
            self.update.effective_user.id = uid
            self.update.effective_chat.type = chat
            await m.set_prompt(self.update, self.ctx)
            await m.admin_button(self.update, self.ctx)
            self.assertFalse(self.ctx.user_data)
            self.assertEqual(m.get_setting("system_prompt"), "")
        self.update.effective_user.id = 123
        await m.set_prompt(self.update, self.ctx)
        self.assertEqual(m.get_setting("system_prompt"), "new")

    async def test_group_requires_membership_and_admin_rights(self):
        await m.allow_chat(self.update, self.ctx)
        self.assertFalse(m.allowed_chat_ids())
        self.bot.get_chat_administrators.return_value = [
            NS(status="administrator", user=NS(id=123))
        ]
        self.bot.get_chat_member.return_value = NS(status="left")
        await m.allow_chat(self.update, self.ctx)
        self.assertFalse(m.allowed_chat_ids())
        self.bot.get_chat_member.return_value = NS(status="member")
        await m.allow_chat(self.update, self.ctx)
        self.assertEqual(m.allowed_chat_ids(), {-10})
        self.assertFalse(m.groups_for("member_chat_ids"))

    async def test_revoke_group_clears_all_permissions(self):
        keys = ("allowed_chat_ids", "member_chat_ids", m.AMBIENT_CHATS)
        m.save_settings({key: "-10,-20" for key in keys})
        self.update.effective_user.id = 456
        await m.deny_chat(self.update, self.ctx)
        self.assertTrue(m.ambient_enabled(-10))
        self.update.effective_user.id = 123
        await m.deny_chat(self.update, self.ctx)
        for key in keys:
            self.assertEqual(m.groups_for(key), {-20})

    def test_group_member_requires_explicit_permission(self):
        self.update.effective_user.id = 456
        m.set_setting("allowed_chat_ids", "-10")
        self.assertIsNone(m.address_text(self.update, self.ctx, "test"))
        m.set_setting("member_chat_ids", "-10")
        self.assertEqual(m.address_text(self.update, self.ctx, "test"), "test")
        self.update.effective_chat.id = -20
        self.assertIsNone(m.address_text(self.update, self.ctx, "test"))

    def test_panel_denies_unknown_or_unconfigured_token(self):
        with TestClient(m.app) as client:
            for path, method in (("", "GET"), ("", "POST"), ("/check", "POST")):
                response = client.request(method, "/admin/unknown" + path)
                self.assertEqual(response.status_code, 404)
            with patch.object(m, "PANEL_TOKEN", ""):
                self.assertEqual(client.get("/admin/" + self.token).status_code, 404)
            m.model_catalog.assert_not_awaited()

    def test_panel_invalid_scope_does_not_change_settings_or_expose_key(self):
        marker = "test-key-not-for-rendering"
        m.save_settings({"llm_api_key": marker, "system_prompt": "old"})
        with TestClient(m.app) as client:
            for members, ambient in (("-20", ""), ("", "-10")):
                response = client.post("/admin/" + self.token, data={
                    "prompt": "new", "allowed_chats": "-10", "member_chats": members,
                    "ambient_chats": ambient, "allow_paid": "1",
                })
                self.assertIn(response.status_code, (400, 422))
                self.assertNotIn(marker, response.text)
                self.assertEqual(m.get_setting("system_prompt"), "old")
                self.assertFalse(m.paid_enabled())
                self.assertFalse(m.allowed_chat_ids())

    def test_cross_site_and_oversized_forms(self):
        with TestClient(m.app) as client:
            url = "/admin/" + self.token
            self.assertEqual(client.post(url, data={"prompt":"x"}, headers={"Sec-Fetch-Site":"cross-site"}).status_code,403)
            self.assertEqual(client.post(url, data={"prompt":"x"*140000}).status_code,413)
            self.assertEqual(client.post(url, json={"prompt":"x"}).status_code,415)
            self.assertEqual(m.get_setting("system_prompt"), "")
