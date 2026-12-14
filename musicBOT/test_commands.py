import asyncio
import json
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from music_bot_2_GPT6 import (JST, MusicBot, Track, FairQueue, QueuePasswordModal,
                            QueueDeleteView, NIGHT_OPERATION_MESSAGE)


class CommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_night_blocks_all_discord_entry_points(self):
        author = SimpleNamespace(id=1)
        self.bot.queue.add(1, [Track(1, "one", "one", "url")])
        for hour, minute in ((21, 55), (23, 59), (0, 0), (7, 59)):
            with self.subTest(hour=hour, minute=minute), patch(
                    "music_bot_2_GPT6.japan_now",
                    return_value=datetime(2026, 10, 21, hour, minute, tzinfo=JST)):
                await self.bot.handle_command(author, "/clear", self.bot.say)
                self.assertIn(1, self.bot.queue.queues)
                self.bot.say.assert_awaited_with(NIGHT_OPERATION_MESSAGE)
                await self.bot.on_message(self.message("!reset"))
                interaction = SimpleNamespace(response=SimpleNamespace(send_message=AsyncMock()))
                await self.bot.slash_command(interaction, "reset")
                modal = QueuePasswordModal(self.bot, 1, "/reset")
                await modal.on_submit(interaction)
                view = QueueDeleteView(self.bot, 1, "/reset")
                await view.confirm.callback(interaction)
                self.assertEqual(interaction.response.send_message.await_count, 3)
                interaction.response.send_message.assert_awaited_with(
                    NIGHT_OPERATION_MESSAGE, ephemeral=True)

    async def test_commands_allowed_before_cutoff_and_at_morning_open(self):
        for hour, minute in ((21, 54), (8, 0)):
            with self.subTest(hour=hour, minute=minute), patch(
                    "music_bot_2_GPT6.japan_now",
                    return_value=datetime(2026, 10, 21, hour, minute, tzinfo=JST)):
                self.bot.say.reset_mock()
                await self.bot.on_message(self.message("!ping"))
                self.bot.say.assert_awaited_once_with("接続OK！")

    async def test_queue_deletion_requires_password(self):
        self.bot.refresh_prefetch = lambda: None
        author = SimpleNamespace(id=1, guild_permissions=SimpleNamespace(manage_guild=True))
        for command in ("/clearuser 2", "/reset"):
            self.bot.queue = FairQueue()
            self.bot.queue.add(1, [Track(1, "one", "one", "url")])
            self.bot.queue.add(2, [Track(2, "two", "two", "url")])
            await self.bot.handle_command(author, command, self.bot.say)
            self.assertEqual(len(self.bot.queue.preview()), 2)
            for password in ("wrong", "１２５９ｃ", "1259c"):
                modal = QueuePasswordModal(self.bot, 1, command)
                modal.password._value = password
                interaction = SimpleNamespace(user=author, response=SimpleNamespace(
                    send_message=AsyncMock(), defer=AsyncMock()),
                    followup=SimpleNamespace(send=AsyncMock()))
                await modal.on_submit(interaction)
                expected = (0 if command == "/reset" else 1) if password == "1259c" else 2
                self.assertEqual(len(self.bot.queue.preview()), expected)
            if command == "/clearuser 2":
                self.assertIn(1, self.bot.queue.queues)
                self.assertNotIn(2, self.bot.queue.queues)

    async def test_clear_does_not_require_password(self):
        self.bot.refresh_prefetch = lambda: None
        self.bot.queue.add(1, [Track(1, "one", "one", "url")])
        self.bot.queue.add(2, [Track(2, "two", "two", "url")])
        await self.bot.handle_command(SimpleNamespace(id=1), "/clear", self.bot.say)
        self.assertNotIn(1, self.bot.queue.queues)
        self.assertIn(2, self.bot.queue.queues)

    async def test_queue_password_is_bound_to_executor(self):
        modal = QueuePasswordModal(self.bot, 1, "/clear")
        modal.password._value = "1259c"
        interaction = SimpleNamespace(user=SimpleNamespace(id=2),
                                      response=SimpleNamespace(send_message=AsyncMock()))
        with patch.object(self.bot, "handle_command", new_callable=AsyncMock) as handle:
            await modal.on_submit(interaction)
            handle.assert_not_awaited()

    async def asyncSetUp(self):
        self.bot = MusicBot(1, "mpv", "deno")
        self.bot.say = AsyncMock()
        self.bot.update_dashboard = AsyncMock()

    async def asyncTearDown(self):
        await self.bot.close()

    def message(self, text, channel=1, bot=False):
        return SimpleNamespace(content=text, author=SimpleNamespace(bot=bot),
                               guild=SimpleNamespace(id=10),
                               channel=SimpleNamespace(id=channel))

    async def test_ping_prefixes(self):
        for text in ("!ping", "/ping", "  !PING  "):
            with self.subTest(text=text):
                self.bot.say.reset_mock()
                await self.bot.on_message(self.message(text))
                self.bot.say.assert_awaited_once_with("接続OK！")

    async def test_faces(self):
        for command, expected in (("./nyaruratohotepu", "(」・ω・)」うー!(/・ω・)/にゃー!"),
                                  ("./umauma", "ｳｯｰｳｯｰｳﾏｳﾏ(ﾟ∀ﾟ)")):
            self.bot.say.reset_mock()
            await self.bot.on_message(self.message(command))
            self.bot.say.assert_awaited_once_with(expected)

    async def test_stop_preserves_current_and_resume_unpauses(self):
        self.bot.refresh_prefetch = lambda: None
        track = Track(1, "user", "song", "url")
        self.bot.current = track
        self.bot.queue.add(1, [Track(1, "user", "next", "url")])
        self.bot.ipc_path = "pipe"
        self.bot.phase = "再生中"
        self.bot.send_ipc = AsyncMock()
        self.bot.skip_current = AsyncMock()
        admin = SimpleNamespace(id=1, guild_permissions=SimpleNamespace(manage_guild=True))
        await self.bot.handle_command(admin, "/stop", self.bot.say)
        self.assertTrue(self.bot.stopped)
        self.assertIs(self.bot.current, track)
        self.assertEqual(len(self.bot.queue.preview()), 1)
        self.bot.skip_current.assert_not_awaited()
        self.bot.send_ipc.assert_awaited_once_with(["set_property", "pause", True])
        with patch.object(self.bot, "night_blocked", return_value=False):
            await self.bot.handle_command(admin, "/resume", self.bot.say)
        self.assertFalse(self.bot.stopped)
        self.assertIs(self.bot.current, track)
        self.assertEqual(self.bot.phase, "再生中")
        self.assertEqual(self.bot.send_ipc.await_args.args[0], ["set_property", "pause", False])

    async def test_stop_during_preparation_does_not_skip(self):
        self.bot.refresh_prefetch = lambda: None
        self.bot.current = Track(1, "user", "song", "url")
        self.bot.phase = "準備中"
        self.bot.skip_current = AsyncMock()
        self.bot.send_ipc = AsyncMock()
        admin = SimpleNamespace(id=1, guild_permissions=SimpleNamespace(manage_guild=True))
        await self.bot.handle_command(admin, "/stop", self.bot.say)
        self.assertTrue(self.bot.stopped)
        self.bot.skip_current.assert_not_awaited()
        self.bot.send_ipc.assert_not_awaited()

    async def test_reset_after_stop_removes_current_and_waiting_tracks(self):
        self.bot.refresh_prefetch = lambda: None
        admin = SimpleNamespace(id=1, guild_permissions=SimpleNamespace(manage_guild=True))
        for phase in ("準備中", "再生中"):
            with self.subTest(phase=phase):
                self.bot.current = Track(1, "user", "song", "url")
                self.bot.phase = phase
                self.bot.skip_event = asyncio.Event()
                self.bot.ipc_path = "pipe" if phase == "再生中" else None
                self.bot.send_ipc = AsyncMock()
                self.bot.queue.add(1, [Track(1, "user", "next", "url")])
                await self.bot.handle_command(admin, "/stop", self.bot.say)
                await self.bot.handle_command(admin, "/reset", self.bot.say, queue_authorized=True)
                self.assertIsNone(self.bot.current)
                self.assertEqual(self.bot.queue.preview(), [])
                self.assertTrue(self.bot.skip_event.is_set())
                self.assertTrue(self.bot.stopped)

    async def test_reset_preserves_playing_track(self):
        self.bot.refresh_prefetch = lambda: None
        admin = SimpleNamespace(id=1, guild_permissions=SimpleNamespace(manage_guild=True))
        track = Track(1, "user", "song", "url")
        self.bot.current = track
        self.bot.skip_event = asyncio.Event()
        await self.bot.handle_command(admin, "/reset", self.bot.say, queue_authorized=True)
        self.assertIs(self.bot.current, track)
        self.assertFalse(self.bot.skip_event.is_set())

    async def test_playlist_accepts_150_tracks_and_rejects_overflow(self):
        self.bot.refresh_prefetch = lambda: None
        author = SimpleNamespace(id=1, display_name="user")
        entries = [{"id": "abcdefghijk", "title": str(i), "duration": 60}
                   for i in range(150)]
        self.bot.run_process = AsyncMock(return_value=json.dumps({"entries": entries}).encode())
        with patch.object(self.bot, "night_blocked", return_value=False):
            await self.bot.add_url(author, "https://www.youtube.com/playlist?list=PLtest", True)
            self.assertEqual(len(self.bot.queue.queues[author.id]), 150)
            args = self.bot.run_process.await_args.args[0]
            self.assertEqual(args[args.index("--playlist-end") + 1], "150")
            await self.bot.add_url(author, "https://www.youtube.com/playlist?list=PLtest", True)
            self.assertEqual(len(self.bot.queue.queues[author.id]), 150)

    async def test_slash_faces_are_public(self):
        for name in ("nyaruratohotepu", "umauma", "ping"):
            interaction = SimpleNamespace(
                guild=SimpleNamespace(id=10), channel_id=1, user=SimpleNamespace(id=1),
                response=SimpleNamespace(defer=AsyncMock()),
                followup=SimpleNamespace(send=AsyncMock()))
            await self.bot.slash_command(interaction, name)
            ephemeral = name == "ping"
            interaction.response.defer.assert_awaited_once_with(thinking=True, ephemeral=ephemeral)
            self.assertEqual(interaction.followup.send.call_args.kwargs["ephemeral"], ephemeral)

    async def test_personal_order(self):
        self.bot.refresh_prefetch = lambda: None
        tracks = [Track(1, "user", str(i), "url") for i in range(3)]
        other = Track(2, "other", "other", "url")
        self.bot.queue.add(1, tracks)
        self.bot.queue.add(2, [other])
        author = SimpleNamespace(id=1)
        await self.bot.handle_command(author, "/first 3", self.bot.say)
        self.assertEqual(list(self.bot.queue.queues[1]), [tracks[2], tracks[0], tracks[1]])
        with patch("music_bot_2_GPT6.random.shuffle", side_effect=lambda items: items.reverse()):
            await self.bot.handle_command(author, "/shuffle", self.bot.say)
        self.assertEqual(list(self.bot.queue.queues[1]), [tracks[1], tracks[0], tracks[2]])
        self.assertEqual(list(self.bot.queue.queues[2]), [other])
        self.assertEqual(list(self.bot.queue.turns), [1, 2])

    def test_failed_user_gets_next_turn_and_preview_agrees(self):
        queue = FairQueue()
        first, second = [Track(1, "user", str(i), "url") for i in range(2)]
        other = Track(2, "other", "other", "url")
        queue.add(1, [first, second])
        queue.add(2, [other])
        self.assertIs(queue.next(), first)
        queue.retry_user = 1
        self.assertEqual(queue.preview(), [second, other])
        self.assertIs(queue.next(), second)
        self.assertIs(queue.next(), other)

    async def test_ignores_other_channels_and_bots(self):
        await self.bot.on_message(self.message("!ping", channel=2))
        await self.bot.on_message(self.message("!ping", bot=True))
        self.bot.say.assert_not_awaited()

    async def test_play_preserves_url(self):
        self.bot.add_url = AsyncMock()
        message = self.message("!play https://youtu.be/abcdefghijk")
        await self.bot.on_message(message)
        self.bot.add_url.assert_awaited_once_with(
            message.author, "https://youtu.be/abcdefghijk", False, self.bot.say)
