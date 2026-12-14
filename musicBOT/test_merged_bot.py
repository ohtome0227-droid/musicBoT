import asyncio
import json
from datetime import datetime
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import music_bot_2_GPT6_maku as bot


class MergedTests(unittest.IsolatedAsyncioTestCase):
    async def test_broadcast_cannot_be_skipped(self):
        client = bot.MusicBot(1, 'mpv', 'deno', 'ffmpeg')
        client.schedule_active = True
        client.skip_event = asyncio.Event()
        try:
            await client.skip_current()
            self.assertFalse(client.skip_event.is_set())
            await client.skip_current(scheduled_end=True)
            self.assertTrue(client.skip_event.is_set())
        finally:
            await client.close()

    async def test_night_operation_boundaries(self):
        client = bot.MusicBot(1, 'mpv', 'deno', 'ffmpeg')
        try:
            for hour, minute, blocked in ((21, 49, False), (21, 50, True),
                                          (22, 0, True), (7, 59, True), (8, 0, False)):
                self.assertEqual(client.night_blocked(datetime(2026, 11, 5, hour, minute, tzinfo=bot.JST)), blocked)
            client.schedule_pending = True
            reply = AsyncMock()
            with patch.object(bot, 'japan_now', return_value=datetime(2026, 11, 5, 21, 50, tzinfo=bot.JST)):
                for command in ('/skip', '/stop', '/pause', '/resume', '/volumeup'):
                    await client.handle_command(None, command, reply)
            self.assertEqual(reply.await_count, 5)
            self.assertFalse(client.stopped)
        finally:
            await client.close()

    async def test_scheduled_playback_stops_at_2200(self):
        client = bot.MusicBot(1, 'mpv', 'deno', 'ffmpeg')
        client.schedule_active = True
        client.skip_current = AsyncMock()
        try:
            before = datetime(2026, 10, 27, 21, 59, 59, tzinfo=bot.JST)
            await client.schedule_tick(before)
            client.skip_current.assert_not_awaited()
            self.assertTrue(client.night_blocked(before))
            end = datetime(2026, 10, 27, 22, 0, tzinfo=bot.JST)
            await client.schedule_tick(end)
            client.skip_current.assert_awaited_once_with(scheduled_end=True)
            self.assertTrue(client.night_blocked(end))
        finally:
            await client.close()

    async def test_pending_schedule_is_cancelled_at_2200(self):
        client = bot.MusicBot(1, 'mpv', 'deno', 'ffmpeg')
        client.schedule_pending = True
        client.refresh_prefetch = lambda: None
        try:
            await client.schedule_tick(datetime(2026, 10, 27, 22, 0, tzinfo=bot.JST))
            self.assertFalse(client.schedule_pending)
            self.assertTrue(client.night_finished)
            self.assertIsNone(client.schedule_track)
        finally:
            await client.close()

    async def test_schedule_moves_to_2150_and_only_runs_once(self):
        client = bot.MusicBot(1, 'mpv', 'deno', 'ffmpeg')
        client.refresh_prefetch = lambda: None
        client.skip_current = AsyncMock()
        for minute in (45, 49):
            await client.schedule_tick(datetime(2026, 10, 27, 21, minute, tzinfo=bot.JST))
            self.assertFalse(client.schedule_pending)
        self.assertIsNotNone(client.schedule_track)
        await client.schedule_tick(datetime(2026, 10, 27, 21, 50, tzinfo=bot.JST))
        self.assertTrue(client.schedule_pending)
        self.assertEqual(client.volume, 30)
        await client.schedule_tick(datetime(2026, 10, 27, 21, 50, tzinfo=bot.JST))
        await client.schedule_tick(datetime(2026, 10, 27, 21, 55, tzinfo=bot.JST))
        client.skip_current.assert_awaited_once()
        await client.close()

    async def test_preview_waits_five_seconds_and_uses_two_volumes(self):
        client = bot.MusicBot(1, 'mpv', 'deno', 'ffmpeg')
        directory = SimpleNamespace(cleanup=lambda: None)
        client.download_track = AsyncMock(return_value=(directory, Path('scheduled.flac')))
        client.run_process = AsyncMock()
        both_started = asyncio.Event()
        started = []
        async def play(args, **kwargs):
            started.append(args)
            if len(started) == 2:
                both_started.set()
            await asyncio.wait_for(both_started.wait(), timeout=1)
        client.run_process.side_effect = play
        async def countdown(seconds):
            client.download_track.assert_awaited_once()
            if seconds == 5:
                client.run_process.assert_not_awaited()
            elif seconds == 3:
                self.assertEqual(len(started), 1)
                self.assertIn('--volume=30', started[0])
            else:
                self.fail(f'Unexpected delay: {seconds}')
        with patch.object(bot.asyncio, 'sleep', new_callable=AsyncMock) as sleep:
            sleep.side_effect = countdown
            await client.test_scheduled_sequence()
        self.assertEqual([call.args[0] for call in sleep.await_args_list], [5, 3])
        calls = client.run_process.await_args_list
        self.assertEqual(len(calls), 2)
        self.assertIn('--volume=30', calls[0].args[0])
        self.assertIn('--volume=40', calls[1].args[0])
        self.assertEqual(Path(calls[1].args[0][-1]).parent, bot.SAMPLE_VOICE_DIR)
        await client.close()

    async def test_preview_preparation_failure_does_not_play_voice_alone(self):
        client = bot.MusicBot(1, 'mpv', 'deno', 'ffmpeg')
        client.download_track = AsyncMock(side_effect=RuntimeError('download failed'))
        client.play_sample_voice = AsyncMock()
        try:
            with self.assertRaisesRegex(RuntimeError, 'download failed'):
                await client.test_scheduled_sequence()
            client.play_sample_voice.assert_not_awaited()
        finally:
            await client.close()

    async def test_random_voice_ignores_other_files(self):
        client = bot.MusicBot(1, 'mpv', 'deno', 'ffmpeg')
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root)
            (folder / 'one.wav').touch()
            (folder / 'two.MP3').touch()
            (folder / 'notes.txt').touch()
            with patch.object(bot, 'SAMPLE_VOICE_DIR', folder), patch.object(
                    bot.random, 'choice', side_effect=lambda files: files[-1]) as choose:
                self.assertEqual(client.choose_sample_voice().name, 'two.MP3')
                self.assertEqual(len(choose.call_args.args[0]), 2)
        await client.close()

    async def test_history_search_and_bulk_limit(self):
        with tempfile.TemporaryDirectory() as root:
            client = bot.MusicBot(123, 'mpv', 'deno', 'ffmpeg')
            client.history = bot.PlayHistory(Path(root) / 'history.sqlite3')
            client.night_blocked = lambda: False
            client.refresh_prefetch = lambda: None
            client.update_dashboard = AsyncMock()
            track = bot.Track(1, 'user', 'ＡＢＣ song', 'https://youtu.be/abcdefghijk')
            client.history.remember(123, track)
            client.history.remember(123, track)
            self.assertEqual(len(client.history.search(123, 'abc')), 1)
            self.assertEqual(client.history.search(456, 'abc'), [])
            reply = AsyncMock()
            await client.search_history(SimpleNamespace(id=1), 'abc', reply)
            self.assertIsInstance(reply.call_args.kwargs['view'], bot.HistoryView)
            reply.call_args.kwargs['view'].stop()
            client.queue.add(1, [track] * 149)
            await client.add_history_results(SimpleNamespace(id=1, display_name='user'),
                                            [('song', track.url)] * 3, reply)
            self.assertEqual(len(client.queue.queues[1]), 150)
            client.night_blocked = lambda: True
            await client.add_history_results(SimpleNamespace(id=2), [('song', track.url)], reply)
            self.assertNotIn(2, client.queue.queues)
            await client.close()

    async def test_download_normalizes_before_returning(self):
        client = bot.MusicBot(123, 'mpv', 'deno', 'ffmpeg')
        async def download(args, **kwargs):
            source = Path(args[args.index('-o') + 1].replace('%(ext)s', 'wav'))
            source.write_bytes(b'audio')
        client.run_process = download
        client.normalize_audio = AsyncMock(side_effect=lambda source, skip: source)
        directory, audio = await client.download_track(bot.Track(1, 'user', 'song', 'url'))
        try:
            client.normalize_audio.assert_awaited_once_with(audio, None)
            self.assertTrue(audio.is_file())
        finally:
            directory.cleanup()
            await client.close()

    async def test_two_pass_normalization(self):
        client = bot.MusicBot(123, 'mpv', 'deno', 'ffmpeg')
        with tempfile.TemporaryDirectory() as root:
            source = Path(root) / 'audio.wav'
            source.write_bytes(b'audio')
            stats = dict(input_i='-25', input_tp='-5', input_lra='3',
                         input_thresh='-35', target_offset='0')
            async def process(args, **kwargs):
                if kwargs.get('capture_stderr'):
                    return json.dumps(stats).encode()
                Path(args[-1]).write_bytes(b'normalized')
                return b''
            client.run_process = AsyncMock(side_effect=process)
            output = await client.normalize_audio(source, asyncio.Event())
            self.assertEqual(output.name, 'normalized.flac')
            self.assertEqual(client.run_process.await_count, 2)
            self.assertIn('measured_I=-25.0', client.run_process.call_args.args[0][-6])
        await client.close()


if __name__ == '__main__':
    unittest.main()
