"""DiscordからYouTube・ニコニコ動画を予約し、PCのスピーカーで再生するBot。
必要: discord.py, yt-dlp[default], mpv, Deno, FFmpeg
実行: py -3.13 music_bot_2_GPT6_maku.py
予約は起動中のみ保持。1投稿1URL、リスト先頭150件、1人の待ち曲150件。
音声を一時取得して再生し、終了・スキップ時に削除します。
"""
import asyncio
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import getpass
import json
import math
import sqlite3
import time
import unicodedata
import os
from pathlib import Path
import re
import random
import shutil
import socket
import sys
import tempfile
from urllib.parse import parse_qs, urlsplit
import uuid

import discord
from discord import app_commands


QUEUE_CHANNEL_ID = 1559531557348450395
QUEUE_STATE = Path(__file__).with_name("queue_message.json")
PREFETCH_COUNT = 3
HISTORY_STATE = Path(__file__).with_name("play_history.sqlite3")
TARGET_LUFS = -16.0
TARGET_TP = -1.5
MAX_GAIN_DB = 12.0
MIN_GAIN_DB = -24.0
MAX_LIMITER_REDUCTION_DB = 6.0
LIMITER_THRESHOLD = round(10 ** (TARGET_TP / 20), 4)
LOUDNESS_ANALYSIS_FILTER = f"loudnorm=I={TARGET_LUFS:g}:TP={TARGET_TP:g}:LRA=11:dual_mono=true:print_format=json"
JST = timezone(timedelta(hours=9))
SCHEDULE_URL = "https://www.youtube.com/watch?v=OgYWssWn7uQ"
CHIME_VOICE_DIR = Path(__file__).with_name("sample_voice2")
SAMPLE_VOICE_DIR = Path(__file__).with_name("sample_voice")
CHIME_VOLUME = 35
SAMPLE_VOICE_VOLUME = 40
SCHEDULE_VOLUME = 30
TEST_SCHEDULE_VOLUME = 30
TEST_SAMPLE_VOICE_VOLUME = 40
SAMPLE_VOICE_DELAY = 3
AUDIO_EXTENSIONS = {".wav", ".mp3", ".m4a", ".flac", ".ogg", ".opus", ".aac", ".webm", ".mp4"}
CHIME_TEST_DATE = "2026-10-16"
VOLUME_STEPS = {"/volumeup": 2, "/volumedown": -2,
                "/volumeup5": 5, "/volumedown5": -5}
NIGHT_OPERATION_MESSAGE = "夜間停止中です。日本時間21:50〜翌8:00はDiscordから操作できません。"


def japan_now():
    return datetime.now(JST)

VIDEO_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")
NICO_ID = re.compile(r"^(?:(?:sm|nm|so)\d+|\d+)$")


def normalize_url(url, force_playlist=False):
    """許可したホストから動画/リストIDのみ取り出しURLを再構築。"""
    p = urlsplit(url.strip().strip("<>"))
    if p.scheme not in ("http", "https") or p.hostname not in {
        "youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be",
        "nicovideo.jp", "www.nicovideo.jp", "sp.nicovideo.jp", "nico.ms"
    } or p.username or p.password or p.port not in (None, 80, 443):
        raise ValueError("YouTube・ニコニコ動画の動画URLか再生リストURLを送ってください。")
    if p.hostname in {"nicovideo.jp", "www.nicovideo.jp", "sp.nicovideo.jp", "nico.ms"}:
        path = p.path.strip("/")
        video = path if p.hostname == "nico.ms" else path.removeprefix("watch/") if path.startswith("watch/") else ""
        if NICO_ID.fullmatch(video):
            if force_playlist:
                raise ValueError("ニコニコ動画のマイリストまたはシリーズURLを送ってください。")
            return "https://www.nicovideo.jp/watch/" + video, False
        listing = re.fullmatch(r"(?:user/\d+/)?mylist/(\d+)|series/(\d+)", path)
        if listing and p.hostname != "nico.ms":
            kind = "mylist" if listing[1] else "series"
            return f"https://www.nicovideo.jp/{kind}/{listing[1] or listing[2]}", True
        raise ValueError("ニコニコ動画の動画・マイリスト・シリーズURLを送ってください。")
    query = parse_qs(p.query)
    video = query.get("v", [""])[0]
    parts = p.path.strip("/").split("/")
    if p.hostname == "youtu.be":
        video = parts[0]
    elif parts[0] in ("shorts", "live", "embed") and len(parts) > 1:
        video = parts[1]
    playlist = query.get("list", [""])[0]
    if force_playlist or not video:
        if playlist and re.fullmatch(r"[A-Za-z0-9_-]+", playlist):
            return "https://www.youtube.com/playlist?list=" + playlist, True
        raise ValueError("再生リストのlist=が含まれるURLを送ってください。")
    if VIDEO_ID.fullmatch(video):
        return "https://www.youtube.com/watch?v=" + video, False
    raise ValueError("動画IDを読み取れません。動画の共有URLを送ってください。")


@dataclass
class Track:
    user_id: int
    user_name: str
    title: str
    url: str


def search_key(text):
    return unicodedata.normalize("NFKC", text).casefold()


class PlayHistory:
    """受付チャンネルごとに動画を重複なく保存する。音声は保存しない。"""
    def __init__(self, path):
        self.path = path

    def connect(self):
        db = sqlite3.connect(self.path)
        try:
            db.execute("""CREATE TABLE IF NOT EXISTS tracks (
                channel_id INTEGER NOT NULL, url TEXT NOT NULL, title TEXT NOT NULL,
                last_played INTEGER NOT NULL, PRIMARY KEY (channel_id, url))""")
        except sqlite3.Error:
            db.close()
            raise
        return db

    def remember(self, channel_id, track):
        db = self.connect()
        try:
            with db:
                db.execute("""INSERT INTO tracks VALUES (?, ?, ?, ?)
                    ON CONFLICT(channel_id, url) DO UPDATE SET
                    title=excluded.title, last_played=excluded.last_played""",
                    (channel_id, track.url, track.title, time.time_ns()))
        finally:
            db.close()

    def search(self, channel_id, query):
        key = search_key(query.strip())
        if not key:
            return []
        db = self.connect()
        try:
            rows = db.execute("SELECT title, url FROM tracks WHERE channel_id=? ORDER BY last_played DESC, url",
                              (channel_id,)).fetchall()
            return [(title, url) for title, url in rows if key in search_key(title)]
        finally:
            db.close()


class HistoryView(discord.ui.View):
    def __init__(self, bot, author_id, results):
        super().__init__(timeout=180)
        self.bot, self.author_id, self.results = bot, author_id, results
        self.page = 0
        self.used = False
        self.refresh()

    def refresh(self):
        start = self.page * 25
        self.choose.options = [discord.SelectOption(label=title[:100], value=str(i),
            description=url[:100]) for i, (title, url) in enumerate(self.results[start:start + 25], start)]
        self.choose.placeholder = f"再生する曲を選択（{self.page + 1}/{(len(self.results) + 24) // 25}ページ）"
        self.previous.disabled = self.page == 0
        self.next_page.disabled = start + 25 >= len(self.results)

    async def interaction_check(self, interaction):
        if self.bot.night_blocked():
            await interaction.response.send_message(NIGHT_OPERATION_MESSAGE, ephemeral=True)
            return False
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("検索した本人が選択してください。", ephemeral=True)
            return False
        if interaction.guild is None or interaction.channel_id != self.bot.channel_id:
            await interaction.response.send_message("音楽受付チャンネルで選択してください。", ephemeral=True)
            return False
        if self.used or self.is_finished():
            await interaction.response.send_message("この候補は選択済み、または期限切れです。もう一度検索してください。", ephemeral=True)
            return False
        return True

    async def consume(self, interaction):
        # 最初のawaitより前に使用済みにし、連打による重複予約を防ぐ。
        if self.used:
            await interaction.response.send_message("選択済みです。もう一度検索してください。", ephemeral=True)
            return False
        self.used = True
        for child in self.children:
            child.disabled = True
        self.stop()
        await interaction.response.edit_message(view=self)
        return True

    @discord.ui.select()
    async def choose(self, interaction: discord.Interaction, select: discord.ui.Select):
        url = self.results[int(select.values[0])][1]
        if not await self.consume(interaction):
            return
        async def reply(text):
            await interaction.followup.send(embed=self.bot.embed(text), ephemeral=True)
        await self.bot.handle_command(interaction.user, "/play " + url, reply)

    @discord.ui.button(label="検索結果をすべて追加", style=discord.ButtonStyle.primary)
    async def add_all(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self.consume(interaction):
            return
        async def reply(text):
            await interaction.followup.send(embed=self.bot.embed(text), ephemeral=True)
        await self.bot.add_history_results(interaction.user, self.results, reply)

    @discord.ui.button(label="前のページ", style=discord.ButtonStyle.secondary)
    async def previous(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page = max(0, self.page - 1)
        self.refresh()
        await interaction.response.edit_message(view=self)

    @discord.ui.button(label="次のページ", style=discord.ButtonStyle.secondary)
    async def next_page(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page = min((len(self.results) - 1) // 25, self.page + 1)
        self.refresh()
        await interaction.response.edit_message(view=self)

    async def on_error(self, interaction, error, item):
        await self.bot.on_command_error(interaction, error)


def measured_loudness_filter(output):
    """FFmpegの解析ログから、全曲一定の固定ゲイン（＋必要時のみピーク保護）を構築する。"""
    text = output.decode("utf-8", errors="replace")
    stats = None
    for block in reversed(re.findall(r"\{[^{}]*\}", text)):
        try:
            parsed = json.loads(block)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict) and "input_i" in parsed and "input_tp" in parsed:
            stats = parsed
            break
    if stats is None:
        raise RuntimeError("音量解析の結果を読み取れませんでした。")
    try:
        loudness = float(stats["input_i"])
        peak = float(stats["input_tp"])
    except (KeyError, TypeError, ValueError) as e:
        raise RuntimeError("音量解析の結果を読み取れませんでした。") from e
    if loudness == -math.inf or peak == -math.inf:
        return None  # 無音は増幅しない。
    if not (math.isfinite(loudness) and math.isfinite(peak)):
        raise RuntimeError("音量解析の結果が不正です。")
    desired_gain = TARGET_LUFS - loudness
    peak_safe_gain = (TARGET_TP - peak) + MAX_LIMITER_REDUCTION_DB
    gain_db = max(MIN_GAIN_DB, min(MAX_GAIN_DB, desired_gain, peak_safe_gain))
    predicted_peak = peak + gain_db
    if abs(gain_db) < 0.1 and predicted_peak <= TARGET_TP:
        return None
    filters = []
    if abs(gain_db) >= 0.1:
        filters.append(f"volume={gain_db:.2f}dB")
    if predicted_peak > TARGET_TP:
        # 一定ゲインのあと、瞬間的なピーク超過だけクリップ防止する（自動ゲイン変動はオフ）。
        filters.append(f"alimiter=limit={LIMITER_THRESHOLD}:attack=5:release=50:level=0")
    return "lavfi=[" + ",".join(filters) + "]"


class FairQueue:
    def __init__(self):
        self.queues = {}
        self.turns = deque()
        self.last_user = None
        self.retry_user = None

    def add(self, user_id, tracks):
        if not tracks:
            return
        if user_id not in self.queues:
            self.queues[user_id] = deque()
            self.turns.append(user_id)
        self.queues[user_id].extend(tracks)

    def next(self):
        if not self.turns:
            return None
        retry = self.retry_user
        self.retry_user = None
        if retry in self.turns:
            self.turns.remove(retry)
            self.turns.appendleft(retry)
        elif len(self.turns) > 1 and self.turns[0] == self.last_user:
            self.turns.rotate(-1)
        user = self.turns.popleft()
        track = self.queues[user].popleft()
        if self.queues[user]:
            self.turns.append(user)
        else:
            del self.queues[user]
        self.last_user = user
        return track

    def clear_user(self, user_id):
        count = len(self.queues.pop(user_id, []))
        self.turns = deque(u for u in self.turns if u != user_id)
        return count

    def dedupe_user(self, user_id):
        own = self.queues.get(user_id)
        if not own:
            return 0
        seen = set()
        unique = deque()
        removed = 0
        for track in own:
            if track.url in seen:
                removed += 1
            else:
                seen.add(track.url)
                unique.append(track)
        self.queues[user_id] = unique
        return removed

    def clear(self):
        count = sum(len(q) for q in self.queues.values())
        self.queues.clear()
        self.turns.clear()
        self.last_user = None
        self.retry_user = None
        return count

    def preview(self, count=10):
        other = FairQueue()
        other.queues = {u: deque(q) for u, q in self.queues.items()}
        other.turns = deque(self.turns)
        other.last_user = self.last_user
        other.retry_user = self.retry_user
        result = []
        for _ in range(count):
            t = other.next()
            if t is None:
                break
            result.append(t)
        return result


class Skipped(Exception):
    pass


class ProcessError(RuntimeError):
    """Discordにも通知する外部プログラムの実行エラー。"""


def track_url(entry, source_url):
    """抽出データを信頼せず、元サービスの動画IDからURLを構築する。"""
    video_id = str(entry.get("id") or "")
    if urlsplit(source_url).hostname == "www.nicovideo.jp":
        if NICO_ID.fullmatch(video_id):
            return "https://www.nicovideo.jp/watch/" + video_id
    elif VIDEO_ID.fullmatch(video_id):
        return "https://www.youtube.com/watch?v=" + video_id
    return None


def executable(name):
    root = Path(__file__).resolve().parent
    filename = name + (".exe" if os.name == "nt" else "")
    for path in (root / filename, root / ".tools" / name / "bin" / filename,
                 root / ".tools" / name / filename):
        if path.is_file():
            return str(path)
    return shutil.which(name)


class QueuePasswordModal(discord.ui.Modal, title="キュー削除の確認"):
    password = discord.ui.TextInput(label="部室のパスワードはなんですか？（半角入力）", max_length=100)

    def __init__(self, bot, author_id, command):
        super().__init__(timeout=120)
        self.bot = bot
        self.author_id = author_id
        self.command = command

    async def on_submit(self, interaction):
        if self.bot.night_blocked():
            await interaction.response.send_message(NIGHT_OPERATION_MESSAGE, ephemeral=True)
            return
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("実行者本人が入力してください。", ephemeral=True)
            return
        if self.password.value != "1259c":
            await interaction.response.send_message("パスワードが違います。削除しませんでした。", ephemeral=True)
            return
        await interaction.response.defer(thinking=True, ephemeral=True)

        async def reply(text):
            await interaction.followup.send(embed=self.bot.embed(text), ephemeral=True)

        await self.bot.handle_command(interaction.user, self.command, reply, queue_authorized=True)


class QueueDeleteView(discord.ui.View):
    def __init__(self, bot, author_id, command):
        super().__init__(timeout=120)
        self.bot = bot
        self.author_id = author_id
        self.command = command

    @discord.ui.button(label="パスワードを入力", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, button):
        if self.bot.night_blocked():
            await interaction.response.send_message(NIGHT_OPERATION_MESSAGE, ephemeral=True)
            return
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("コマンドの実行者だけが操作できます。", ephemeral=True)
            return
        await interaction.response.send_modal(QueuePasswordModal(self.bot, self.author_id, self.command))


class MusicBot(discord.Client):
    def __init__(self, channel_id, mpv, deno, ffmpeg=None):
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(intents=intents, allowed_mentions=discord.AllowedMentions.none())
        self.channel_id, self.mpv, self.deno = channel_id, mpv, deno
        self.ffmpeg = ffmpeg or executable("ffmpeg")
        self.history = PlayHistory(HISTORY_STATE)
        self.queue = FairQueue()
        self.queue_generation = 0
        self.wake = asyncio.Event()
        self.add_lock = asyncio.Lock()
        self.current = None
        self.skip_event = None
        self.phase = "待機中"
        self.stopped = False
        self.worker = None
        self.processes = set()
        self.ipc_path = None
        self.volume = 20
        self.volume_lock = asyncio.Lock()
        self.downloads = {}
        self.download_tasks = set()
        self.tree = app_commands.CommandTree(self)
        self.dashboard_lock = asyncio.Lock()
        self.dashboard_message = None
        self.dashboard_payload = None
        self.dashboard_worker = None
        self.last_errors = {}
        self.schedule_worker = None
        self.schedule_track = None
        self.schedule_date = None
        self.schedule_started = False
        self.schedule_pending = False
        self.schedule_active = False
        self.night_finished = False
        self.chime_done = set()
        self.chime_active = False
        self.chime_idle = asyncio.Event()
        self.chime_idle.set()
        self.register_commands()
        self.tree.on_error = self.on_command_error

    async def setup_hook(self):
        channel = await self.fetch_channel(self.channel_id)
        queue_channel = await self.fetch_channel(QUEUE_CHANNEL_ID)
        if not isinstance(channel, discord.TextChannel) or not isinstance(queue_channel, discord.TextChannel):
            raise ValueError("受付・キュー表示先にはテキストチャンネルを指定してください。")
        if channel.guild.id != queue_channel.guild.id:
            raise ValueError("受付・キュー表示先は同じサーバーにしてください。")
        guild = discord.Object(id=channel.guild.id)
        self.tree.copy_global_to(guild=guild)
        await self.tree.sync(guild=guild)
        self.worker = asyncio.create_task(self.playback_loop())
        self.dashboard_worker = asyncio.create_task(self.dashboard_loop())
        self.schedule_worker = asyncio.create_task(self.schedule_loop())

    async def close(self):
        if self.schedule_worker:
            self.schedule_worker.cancel()
            await asyncio.gather(self.schedule_worker, return_exceptions=True)
        if self.dashboard_worker:
            self.dashboard_worker.cancel()
            await asyncio.gather(self.dashboard_worker, return_exceptions=True)
        if self.worker:
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)
        for task in list(self.downloads.values()):
            self.discard_download(task)
        self.downloads.clear()
        await asyncio.gather(*self.download_tasks, return_exceptions=True)
        for process in list(self.processes):
            await self.kill(process)
        await super().close()

    async def on_ready(self):
        print(f"接続成功: {self.user}\n指定チャンネルにYouTube・ニコニコ動画のURLを送ってください。終了はCtrl+C。")

    async def say(self, text, error=False, **kwargs):
        try:
            channel = self.get_channel(self.channel_id) or await self.fetch_channel(self.channel_id)
            if channel:
                embed = self.embed(text)
                if error:
                    embed.title = "Music Bot エラー"
                    embed.colour = discord.Colour.red()
                await channel.send(embed=embed, **kwargs)
        except discord.HTTPException as e:
            print(f"Discordへ返信できません: {type(e).__name__}")

    async def report_error(self, context, error, repeat=False):
        detail = f"{type(error).__name__}: {error}"
        token = getattr(self.http, "token", None)
        if token:
            detail = detail.replace(token, "[トークン非表示]")
        # 外部ツールが出力する署名付きURL・認証情報を共有しない。
        detail = re.sub(r"https?://[^\s<>]+", lambda match: match[0].split("?")[0].split("#")[0], detail)
        detail = re.sub(r"(?i)(authorization|cookie|token|password)(\s*[:=]\s*)[^\s]+",
                        r"\1\2[非表示]", detail)
        detail = re.sub(r"\x1b\[[0-9;]*m", "", detail)
        key = (context, detail)
        now = asyncio.get_running_loop().time()
        if repeat and now - self.last_errors.get(key, -300) < 300:
            return
        self.last_errors = {k: t for k, t in self.last_errors.items() if now - t < 300}
        self.last_errors[key] = now
        print(f"{context}: {detail}")
        await self.say(f"{context[:300]}\n{discord.utils.escape_markdown(detail[-3000:])}", error=True)

    async def on_error(self, event_method, *args, **kwargs):
        await self.report_error(f"イベント処理失敗: {event_method}", sys.exception())

    async def on_command_error(self, interaction, error):
        await self.report_error("スラッシュコマンド処理失敗", getattr(error, "original", error))
        try:
            embed = self.embed("処理に失敗しました。詳細を音楽受付チャンネルに送信しました。")
            if interaction.response.is_done():
                await interaction.followup.send(embed=embed, ephemeral=True)
            else:
                await interaction.response.send_message(embed=embed, ephemeral=True)
        except discord.HTTPException:
            pass

    @staticmethod
    def embed(text):
        return discord.Embed(title="Music Bot", description=text[:4000], colour=discord.Colour.blurple())

    def queue_embed(self):
        count = sum(len(q) for q in self.queue.queues.values())
        state = "停止中" if self.stopped else self.phase
        embed = discord.Embed(title="ミュージックキュー", colour=discord.Colour.blurple())
        embed.add_field(name="状態", value=state, inline=False)
        current = self.current
        embed.add_field(name="現在の曲", value=(
            f"[{discord.utils.escape_markdown(current.title[:180])}]({current.url})\n"
            f"投稿者: {discord.utils.escape_markdown(current.user_name[:80])}"
        ) if current else "再生していません。", inline=False)
        # Embedの上限を超える場合は残り件数を表示する。
        lines, shown = [], 0
        for i, track in enumerate(self.queue.preview(count), 1):
            line = (f"{i}. [{discord.utils.escape_markdown(track.title[:60])}]({track.url})"
                    f" — {discord.utils.escape_markdown(track.user_name[:24])}")
            if sum(len(x) + 1 for x in lines) + len(line) > 3900:
                break
            lines.append(line)
            shown += 1
        embed.description = "\n".join(lines) or "予約はありません。"
        embed.set_footer(text=f"待ち曲: {count}曲 | 表示: {shown}曲 | ユーザー交互の予測順" +
                              (f" | ほか{count - shown}曲" if count > shown else ""))
        return embed

    async def update_dashboard(self):
        async with self.dashboard_lock:
            try:
                channel = self.get_channel(QUEUE_CHANNEL_ID) or await self.fetch_channel(QUEUE_CHANNEL_ID)
                if self.dashboard_message is None:
                    try:
                        saved = json.loads(QUEUE_STATE.read_text(encoding="utf-8"))
                        if saved.get("channel_id") == QUEUE_CHANNEL_ID:
                            message = await channel.fetch_message(int(saved["message_id"]))
                            if message.author.id == self.user.id:
                                self.dashboard_message = message
                    except (OSError, ValueError, KeyError, discord.NotFound):
                        pass
                embed = self.queue_embed()
                payload = embed.to_dict()
                if self.dashboard_message is not None and payload == self.dashboard_payload:
                    # 定期的に存在を確認し、手動削除からも復旧する。
                    await channel.fetch_message(self.dashboard_message.id)
                    return
                if self.dashboard_message is not None:
                    try:
                        await self.dashboard_message.edit(content=None, embed=embed)
                    except discord.NotFound:
                        self.dashboard_message = None
                if self.dashboard_message is None:
                    self.dashboard_message = await channel.send(embed=embed)
                    try:
                        QUEUE_STATE.write_text(json.dumps({"channel_id": QUEUE_CHANNEL_ID,
                            "message_id": self.dashboard_message.id}), encoding="utf-8")
                    except OSError as e:
                        await self.report_error("キューメッセージIDの保存失敗", e, repeat=True)
                self.dashboard_payload = payload
            except discord.NotFound:
                self.dashboard_message = None
                self.dashboard_payload = None
            except discord.HTTPException as e:
                await self.report_error("キュー表示更新失敗", e, repeat=True)

    async def dashboard_loop(self):
        await self.wait_until_ready()
        while True:
            await self.update_dashboard()
            await asyncio.sleep(15)

    def register_commands(self):
        descriptions = {"ping": "接続を確認", "help": "使い方を表示", "queue": "キューを表示",
            "now": "現在の曲を表示", "skip": "現在の曲をスキップ", "pause": "一時停止",
            "resume": "再生を再開", "clear": "自分の待ち曲を削除", "stop": "予約を残して停止",
            "clearuser": "指定ユーザーの待ち曲を削除（パスワード必須）",
            "reset": "全員の待ち曲をリセット（サーバー管理者のみ・再生中の曲は継続）",
            "play": "YouTube・ニコニコ動画のURLから曲を追加", "playlist": "再生リスト・マイリスト・シリーズを追加",
            "playfirst": "URLを自分の待ち曲の先頭へ追加", "shuffle": "自分の待ち曲をシャッフル",
            "first": "自分の待ち曲の指定番号を先頭へ移動", "dedupe": "自分の待ち曲から重複を削除",
            "nyaruratohotepu": "うー！にゃー！", "umauma": "ウマウマ"}
        descriptions.update({"volumeup": "音量を2ポイント上げる（最大100%）",
                             "volumedown": "音量を2ポイント下げる（最小0%）",
                             "volumeup5": "音量を5ポイント上げる（最大100%）",
                             "volumedown5": "音量を5ポイント下げる（最小0%）"})
        descriptions["search"] = "再生履歴をタイトルの一部で検索して選択"
        def callback_for(name):
            if name == "search":
                async def with_title(interaction: discord.Interaction, title: str):
                    await self.slash_command(interaction, name, title)
                return with_title
            if name == "clearuser":
                async def with_user(interaction: discord.Interaction, user: discord.Member):
                    await self.slash_command(interaction, name, str(user.id))
                return with_user
            if name == "first":
                async def with_number(interaction: discord.Interaction, number: int):
                    await self.slash_command(interaction, name, str(number))
                return with_number
            if name in ("play", "playlist", "playfirst"):
                async def with_url(interaction: discord.Interaction, url: str):
                    await self.slash_command(interaction, name, url)
                return with_url
            async def without_url(interaction: discord.Interaction):
                await self.slash_command(interaction, name)
            return without_url
        for name, description in descriptions.items():
            self.tree.add_command(app_commands.Command(name=name, description=description,
                                                       callback=callback_for(name)))

    async def slash_command(self, interaction, name, url=None):
        if self.night_blocked():
            await interaction.response.send_message(NIGHT_OPERATION_MESSAGE, ephemeral=True)
            return
        if interaction.guild is None or interaction.channel_id != self.channel_id:
            await interaction.response.send_message(embed=self.embed(
                f"音楽受付チャンネル <#{self.channel_id}> で使ってください。"), ephemeral=True)
            return
        if name in ("clearuser", "reset"):
            await interaction.response.send_modal(QueuePasswordModal(
                self, interaction.user.id, f"/{name}" + (f" {url}" if url else "")))
            return
        ephemeral = name not in ("nyaruratohotepu", "umauma")
        await interaction.response.defer(thinking=True, ephemeral=ephemeral)
        async def reply(text, **kwargs):
            await interaction.followup.send(embed=self.embed(text), ephemeral=ephemeral, **kwargs)
        await self.handle_command(interaction.user, f"/{name}" + (f" {url}" if url else ""), reply)

    async def search_history(self, author, query, reply):
        if not query.strip():
            await reply("/search の title に動画タイトルの一部を入力してください。例: !search 曲名")
            return
        if self.night_blocked():
            await reply(NIGHT_OPERATION_MESSAGE)
            return
        results = self.history.search(self.channel_id, query)
        if not results:
            await reply("一致する再生履歴がありません。初めての曲はURLで追加してください。")
            return
        await reply(f"再生履歴に{len(results)}件見つかりました。下の候補から曲を選ぶか、すべて追加できます。\n"
                    "すべて追加は全ページが対象です（自分の待ち曲150曲まで）。\n"
                    "新しく再生した順です。選択期限は3分です。",
                    view=HistoryView(self, author.id, results))

    async def add_history_results(self, author, results, reply):
        # 保存済みの動画情報を使い、一括追加のための外部取得は行わない。
        # 公開状態や音声の取得可否は、通常と同じ再生処理で確認する。
        generation = self.queue_generation
        async with self.add_lock:
            if self.night_blocked():
                await reply(NIGHT_OPERATION_MESSAGE)
                return
            if generation != self.queue_generation:
                await reply("キューがリセットされたため、この追加を取り消しました。")
                return
            room = max(0, 150 - len(self.queue.queues.get(author.id, [])))
            tracks = []
            for title, raw_url in results[:room]:
                url, is_playlist = normalize_url(raw_url)
                if is_playlist:
                    raise ValueError("再生履歴に動画以外のURLが含まれています。")
                tracks.append(Track(author.id, author.display_name, title, url))
            self.queue.add(author.id, tracks)
            if tracks:
                self.wake.set()
        self.refresh_prefetch()
        await self.update_dashboard()
        text = f"検索結果{len(results)}曲のうち{len(tracks)}曲を、あなたのキューに追加しました。"
        if len(tracks) < len(results):
            text += f"\n待ち曲は1人150曲までのため、残り{len(results) - len(tracks)}曲は追加していません。"
        if self.stopped:
            text += "\n停止中です。/resumeで開始できます。"
        await reply(text)

    async def analyze_loudness(self, source, skip):
        """全曲のラウドネスを解析し、mpv用の一定ゲインフィルターを返す。再エンコードは行わない。"""
        if not self.ffmpeg:
            raise RuntimeError("自動音量調整にはFFmpegが必要です。.tools/ffmpeg/bin に配置してください。")
        args = [self.ffmpeg, "-nostdin", "-hide_banner", "-nostats", "-i", str(source),
                "-map", "0:a:0", "-vn", "-sn", "-dn",
                "-af", LOUDNESS_ANALYSIS_FILTER, "-f", "null", "-"]
        analysis = await self.run_process(args, timeout=600, skip=skip, capture_stderr=True)
        return measured_loudness_filter(analysis)

    async def kill(self, process):
        if process.returncode is None:
            if os.name == "nt":
                # ランチャー経由で起動した再生ソフトも、子プロセスごと停止する。
                taskkill = str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "taskkill.exe")
                try:
                    killer = await asyncio.create_subprocess_exec(
                        taskkill, "/PID", str(process.pid), "/T", "/F",
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                    )
                    try:
                        await asyncio.wait_for(killer.wait(), 3)
                    except asyncio.TimeoutError:
                        killer.kill()
                        await killer.wait()
                except OSError:
                    pass  # taskkillが使えない場合は直接終了を試みる。
            if process.returncode is not None:
                return
            try:
                process.terminate()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(process.wait(), 3)
            except asyncio.TimeoutError:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                await process.wait()

    async def run_process(self, args, timeout=None, skip=None, capture_stderr=False):
        """シェルを使わず起動し、スキップ/終了時には子プロセスも止める。"""
        if skip and skip.is_set():
            raise Skipped()
        proc = await asyncio.create_subprocess_exec(
            *args, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        self.processes.add(proc)
        output = asyncio.create_task(proc.communicate())
        skip_task = asyncio.create_task(skip.wait()) if skip else None
        try:
            tasks = {output} | ({skip_task} if skip_task else set())
            done, _ = await asyncio.wait(tasks, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            if skip and skip.is_set():
                raise Skipped()
            if output not in done:
                await self.kill(proc)
                out, err = await output
                detail = (err or out).decode("utf-8", errors="replace")[-2400:]
                raise TimeoutError(f"外部プログラムが{timeout}秒以内に完了しませんでした。\n{detail}")
            out, err = output.result()
            if proc.returncode:
                detail = (err or out).decode("utf-8", errors="replace")[-2400:]
                raise ProcessError(f"取得・再生に失敗しました（終了コード {proc.returncode}）。\n{detail or '詳細出力なし'}")
            if b"ERROR:" in err:
                await self.report_error("一部の動画を取得できませんでした",
                                        ProcessError(err.decode("utf-8", errors="replace")[-2400:]))
            return err if capture_stderr else out
        finally:
            if skip_task:
                skip_task.cancel()
                await asyncio.gather(skip_task, return_exceptions=True)
            await self.kill(proc)
            await asyncio.gather(output, return_exceptions=True)
            self.processes.discard(proc)

    def ytdlp(self):
        return [sys.executable, "-m", "yt_dlp", "--ignore-config", "--no-warnings",
                "--socket-timeout", "15", "--retries", "5", "--fragment-retries", "5",
                "--js-runtimes", "deno:" + self.deno]

    async def add_url(self, author, raw_url, force_playlist, reply=None, first=False):
        reply = reply or self.say
        if self.night_blocked():
            await reply("夜間停止中です。曲の受付・再生は日本時間8:00からです。")
            return
        url, is_playlist = normalize_url(raw_url, force_playlist)
        generation = self.queue_generation
        async with self.add_lock:
            if generation != self.queue_generation:
                await reply("キューがリセットされたため、この追加を取り消しました。")
                return
            await reply("再生リストを確認しています（先頭150件まで）…" if is_playlist else "動画を確認しています…")
            args = self.ytdlp() + ["--skip-download", "--dump-single-json"]
            args += ["--flat-playlist", "--playlist-end", "150", "--ignore-errors"] if is_playlist else ["--no-playlist"]
            data = json.loads((await self.run_process(args + ["--", url], timeout=120)).decode("utf-8"))
            if generation != self.queue_generation:
                await reply("キューがリセットされたため、この追加を取り消しました。")
                return
            entries = data.get("entries", []) if is_playlist else [data]
            if self.night_blocked():
                await reply("夜間停止に入ったため、曲の追加を取り消しました。")
                return
            room = 150 - len(self.queue.queues.get(author.id, []))
            tracks = []
            for entry in entries:
                if not entry or entry.get("is_live") or entry.get("duration", 0) and entry["duration"] > 2700:
                    continue
                video_url = track_url(entry, url)
                if not video_url:
                    continue
                tracks.append(Track(author.id, author.display_name, entry.get("title") or str(entry["id"]),
                                    video_url))
            accepted = tracks[:max(0, room)]
            if not accepted:
                await reply("追加できる曲がありません。公開状態・45分以内か・予約上限を確認してください。")
                return
            self.queue.add(author.id, accepted)
            if first:
                own = self.queue.queues[author.id]
                own.rotate(len(accepted))
            self.refresh_prefetch()
            self.wake.set()
            await self.update_dashboard()
            await reply(f"{author.display_name}さんの曲を{len(accepted)}曲追加しました。" +
                           ("\n停止中です。/resumeで開始できます。" if self.stopped else ""))

    def controller(self, author):
        return author.guild_permissions.manage_guild or bool(self.current and self.current.user_id == author.id)

    async def skip_current(self, *, scheduled_end=False):
        if self.schedule_active and not scheduled_end:
            return
        # await中に次の曲へ進んでも、その曲のイベントを操作しない。
        skip = self.skip_event
        if skip is None:
            return
        try:
            if self.ipc_path and self.phase in ("再生中", "一時停止中"):
                await self.send_ipc(["quit"])
        except (ValueError, OSError):
            pass  # IPCが未準備でも、イベント経由でプロセスを停止する。
        finally:
            skip.set()
            self.wake.set()

    async def send_ipc(self, command):
        path = self.ipc_path
        if not path or self.phase not in ("再生中", "一時停止中"):
            raise ValueError("音声の準備中、または再生していません。")
        payload = (json.dumps({"command": command}) + "\n").encode()

        def send():
            if os.name == "nt":
                with open(path, "r+b", buffering=0) as pipe:
                    pipe.write(payload)
            else:
                with socket.socket(socket.AF_UNIX) as sock:
                    sock.settimeout(2)
                    sock.connect(path)
                    sock.sendall(payload)
        for attempt in range(10):
            try:
                await asyncio.to_thread(send)
                return
            except OSError:
                if attempt == 9:
                    raise ValueError("再生操作に失敗しました。少し待ってもう一度送ってください。")
                await asyncio.sleep(0.1)

    async def on_message(self, message):
        if message.author.bot or not message.guild or message.channel.id != self.channel_id:
            return
        text = message.content.strip()
        if text.startswith("./"):
            text = text[1:]
        elif text.startswith("!"):
            text = "/" + text[1:]
        if self.night_blocked():
            await self.say(NIGHT_OPERATION_MESSAGE)
            return
        if text and text.split(maxsplit=1)[0].lower() in ("/clearuser", "/reset"):
            await message.channel.send("部室のパスワードはなんですか？（半角入力）",
                                       view=QueueDeleteView(self, message.author.id, text))
            return
        await self.handle_command(message.author, text, self.say)

    async def handle_command(self, author, text, reply, *, queue_authorized=False):
        if self.night_blocked():
            await reply(NIGHT_OPERATION_MESSAGE)
            return
        command = text.split(maxsplit=1)[0].lower() if text else ""
        try:
            if command in ("/clearuser", "/reset") and not queue_authorized:
                await reply("削除にはパスワード確認が必要です。スラッシュコマンドを実行してください。")
                return
            if self.chime_active and (command in ("/skip", "/pause", "/resume", "/stop") or command in VOLUME_STEPS):
                await reply("時報の再生中です。音源が終わってから操作してください。")
                return
            if command == "/resume" and self.night_blocked():
                await reply("夜間停止中です。日本時間8:00まで再生できません。")
                return
            if command == "/ping":
                await reply("接続OK！")
            elif command == "/nyaruratohotepu":
                await reply("(」・ω・)」うー!(/・ω・)/にゃー!")
            elif command == "/umauma":
                await reply("ｳｯｰｳｯｰｳﾏｳﾏ(ﾟ∀ﾟ)")
            elif command in ("/shuffle", "/first"):
                own = self.queue.queues.get(author.id)
                if not own:
                    await reply("あなたの待ち曲はありません。")
                    return
                tracks = list(own)
                if command == "/shuffle":
                    random.shuffle(tracks)
                else:
                    argument = text.split(maxsplit=1)
                    if len(argument) != 2 or not argument[1].isdigit() or not 1 <= int(argument[1]) <= len(tracks):
                        await reply(f"/first 番号: 自分の待ち曲の1～{len(tracks)}を指定してください。")
                        return
                    tracks.insert(0, tracks.pop(int(argument[1]) - 1))
                self.queue.queues[author.id] = deque(tracks)
                await reply("あなたの待ち曲の順番を変更しました。\n" + "\n".join(
                    f"{i}. {t.title[:60]}" for i, t in enumerate(tracks, 1)))
            elif command == "/help":
                await reply("【音楽Botの使い方・予約と検索】\n"
                            "音楽受付チャンネルで操作してください。音声はBotを動かすPCから流れます。\n"
                            "./・!・/の形式で利用できます（例: ./play URL、!play URL、/play）。\n\n"
                            "./play URL：YouTube・ニコニコ動画の曲を1曲予約\n"
                            "./playlist URL：再生リスト・マイリスト・シリーズを追加\n"
                            "./search 曲名：過去の再生履歴をタイトルの一部で検索し、選択・一括追加\n"
                            "./play 曲名：履歴検索（テキスト投稿時）\n"
                            "URLだけの投稿でも予約、曲名だけの投稿でも履歴検索できます。\n"
                            "検索は保存済みの再生履歴が対象です。\n"
                            "./playfirst URL：自分の待ち曲の先頭へ追加\n"
                            "./queue：待ち曲数と先頭10曲の予測順を表示\n"
                            "./now：現在の曲・投稿者・再生状態を表示\n"
                            "./shuffle：自分の待ち曲をシャッフル\n"
                            "./first 番号：自分の待ち曲の指定番号を先頭へ移動（例: ./first 3）\n"
                            "予約は利用者ごとに交互再生します。1曲45分以内、1人の待ち曲150曲、リスト先頭150件までです。")
                await reply("【再生操作・音量・削除】\n"
                            "./skip：現在の曲をスキップ\n"
                            "./pause：一時停止\n"
                            "./resume：再生を再開（./stopからの再開は管理者のみ）\n"
                            "./volumeup：音量を2ポイント上げる\n"
                            "./volumedown：音量を2ポイント下げる\n"
                            "./volumeup5：音量を5ポイント上げる\n"
                            "./volumedown5：音量を5ポイント下げる\n"
                            "音量は0～100%（通常起動時20%）。変更は次の曲にも引き継ぎます。\n"
                            "スキップ・一時停止・再開・音量調整は、現在の曲を追加した本人かサーバー管理者が操作できます。\n"
                            "時刻指定音源の音量は受付チャンネルの利用者が調整できます。\n\n"
                            "./clear：自分の待ち曲を削除\n"
                            "./dedupe：自分の待ち曲から同じ曲の重複を削除\n"
                            "./clearuser @ユーザー：指定ユーザーの待ち曲を削除（ID指定も可・パスワード確認あり）\n"
                            "./reset：全員の待ち曲を削除（管理者のみ・パスワード確認あり）\n"
                            "待ち曲の削除中も再生は継続します。./resetでは停止中の曲も削除します。\n"
                            "./stop：現在の曲と予約を保持して停止（管理者のみ）")
                await reply("【その他・時刻指定再生】\n"
                            "./ping：Botの接続確認\n"
                            "./help：この説明とコマンド一覧を表示\n"
                            "./nyaruratohotepu：「うー！にゃー！」の顔文字を表示\n"
                            "./umauma：ウマウマの顔文字を表示\n\n"
                            "毎日21:50（日本時間）に「～蛍の光～閉店の時間」を30%で開始し、"
                            "3秒後にsample_voiceのランダム音源を40%で重ねて再生します。\n"
                            "指定再生の終了時は全員の予約をリセットします。\n"
                            "日本時間21:50～翌8:00は全コマンドを受け付けません。\n"
                            "時報の再生中はスキップ・一時停止・再開・停止・音量変更を受け付けません。")
            elif command == "/search":
                await self.search_history(author, text.partition(" ")[2], reply)
            elif command == "/queue":
                upcoming = self.queue.preview()
                count = sum(len(q) for q in self.queue.queues.values())
                listing = "\n".join(f"{i}. {t.title[:80]} — {t.user_name[:40]}" for i, t in enumerate(upcoming, 1))
                await reply(f"待ち曲: {count}曲（先頭10曲・現在の予測順）\n" + (listing or "予約はありません。"))
            elif command == "/now":
                await reply(f"{self.phase}: {self.current.title[:150]}\n投稿者: {self.current.user_name}"
                               if self.current else ("停止中です。" if self.stopped else "待機中です。"))
            elif command == "/clear":
                await reply(f"あなたの待ち曲を{self.queue.clear_user(author.id)}曲削除しました。")
            elif command == "/dedupe":
                if not self.queue.queues.get(author.id):
                    await reply("あなたの待ち曲はありません。")
                    return
                removed = self.queue.dedupe_user(author.id)
                if removed:
                    await reply(f"あなたの待ち曲から重複している{removed}曲を削除しました。")
                else:
                    await reply("あなたの待ち曲に重複はありませんでした。")
            elif command == "/clearuser":
                argument = text.split(maxsplit=1)
                target = re.fullmatch(r"(?:<@!?(\d+)>|(\d+))", argument[1]) if len(argument) == 2 else None
                if target is None or int(target.group(1) or target.group(2)) <= 0:
                    await reply("/clearuser の後にユーザーのメンションまたはIDを指定してください。")
                    return
                user_id = int(target.group(1) or target.group(2))
                count = self.queue.clear_user(user_id)
                await reply(f"<@{user_id}> の待ち曲を{count}曲削除しました。再生中の曲は継続します。")
            elif command == "/reset":
                if not author.guild_permissions.manage_guild:
                    await reply("/resetはサーバー管理権限のある人が使えます。")
                    return
                self.queue_generation += 1
                count = self.queue.clear()
                if self.stopped and self.current:
                    await self.skip_current()
                    self.current = None
                    count += 1
                await reply(f"キューをリセットし、全員の待ち曲を{count}曲削除しました。" +
                            ("停止中の曲も削除しました。" if self.stopped else "再生中の曲は継続します。"))
            elif command == "/stop":
                if not author.guild_permissions.manage_guild:
                    await reply("/stopはサーバー管理権限のある人が使えます。")
                    return
                if self.current and self.ipc_path and self.phase == "再生中":
                    await self.send_ipc(["set_property", "pause", True])
                    self.phase = "一時停止中"
                self.stopped = True
                await reply("停止しました。現在の曲と待ち曲は残ります。/resumeで再開します。")
            elif command in ("/skip", "/pause", "/resume") or command in VOLUME_STEPS:
                if command == "/resume" and self.stopped:
                    if not author.guild_permissions.manage_guild:
                        await reply("停止からの再開はサーバー管理権限のある人が操作してください。")
                        return
                    if self.current and self.ipc_path and self.phase == "一時停止中":
                        await self.send_ipc(["set_property", "pause", False])
                        self.phase = "再生中"
                    self.stopped = False
                    self.wake.set()
                    await reply("再生を再開します。")
                    return
                if not self.current:
                    await reply("現在再生していません。")
                    return
                if not self.controller(author) and not (self.schedule_active and command in VOLUME_STEPS):
                    await reply("この操作は、現在の曲を追加した本人かサーバー管理者が使えます。")
                    return
                if command == "/skip":
                    await self.skip_current()
                    await reply("この曲をスキップします。")
                elif command in VOLUME_STEPS:
                    async with self.volume_lock:
                        volume = max(0, min(100, self.volume + VOLUME_STEPS[command]))
                        await self.send_ipc(["set_property", "volume", volume])
                        self.volume = volume
                    await reply(f"音量を{volume}%に設定しました。")
                else:
                    await self.send_ipc(["set_property", "pause", command == "/pause"])
                    self.phase = "一時停止中" if command == "/pause" else "再生中"
                    await reply(self.phase + "です。")
            else:
                match = re.search(r"https?://[^\s<>]+", text)
                if match:
                    if command == "/playfirst":
                        await self.add_url(author, match.group().rstrip("。"), False, reply, first=True)
                    else:
                        await self.add_url(author, match.group().rstrip("。"), command == "/playlist", reply)
                elif command in ("/playlist", "/playfirst"):
                    await reply(command + " の後にURLを付けてください。")
                elif command == "/play":
                    await self.search_history(author, text.partition(" ")[2], reply)
                elif text and not text.startswith(("/", "!")):
                    await self.search_history(author, text, reply)
        except (ValueError, RuntimeError, TimeoutError, OSError, json.JSONDecodeError, sqlite3.Error) as e:
            await self.report_error(f"コマンド処理失敗: {command[:40]}", e)
            if reply != self.say:
                await reply("処理に失敗しました。詳細を音楽受付チャンネルに送信しました。")

        finally:
            self.refresh_prefetch()
            await self.update_dashboard()

    @staticmethod
    def discard_download(task):
        def cleanup(done):
            if not done.cancelled() and done.exception() is None:
                done.result()[0].cleanup()
        task.add_done_callback(cleanup)
        if not task.done():
            task.cancel()

    async def download_track(self, track):
        directory = tempfile.TemporaryDirectory(prefix="discord-music-")
        root = Path(directory.name)
        try:
            await self.run_process(self.ytdlp() + [
                "--no-playlist", "--no-progress", "--max-filesize", "100M",
                "--match-filters", "!is_live & duration <= 2700",
                "-f", "bestaudio/best", "-o", str(root / "audio.%(ext)s"), "--", track.url
            ], timeout=300)
            files = [p for p in root.glob("audio.*") if p.suffix in {
                ".m4a", ".webm", ".mp4", ".mp3", ".opus", ".ogg", ".aac", ".flac", ".wav"
            }]
            if len(files) != 1:
                raise RuntimeError("音声を取得できませんでした。ライブ配信・45分超・サイズ超過の曲は対象外です。")
            audio_filter = await self.analyze_loudness(files[0], None)
            return directory, files[0], audio_filter
        except BaseException:
            directory.cleanup()
            raise

    def refresh_prefetch(self):
        # 同じURLの別予約も個別に管理し、ユーザー交互の予測順に追従する。
        tracks = ([self.current] if self.current else []) + self.queue.preview(PREFETCH_COUNT)
        if self.schedule_track and all(t is not self.schedule_track for t in tracks):
            tracks.append(self.schedule_track)
        wanted = {id(track) for track in tracks}
        for key in list(self.downloads):
            if key not in wanted:
                self.discard_download(self.downloads.pop(key))
        for track in tracks:
            if id(track) not in self.downloads:
                task = asyncio.create_task(self.download_track(track))
                self.downloads[id(track)] = task
                self.download_tasks.add(task)
                task.add_done_callback(self.download_tasks.discard)
                # 先読み失敗は再生順が来たときに通知する。
                task.add_done_callback(lambda done: None if done.cancelled() else done.exception())

    def night_blocked(self, now=None):
        now = now or japan_now()
        minutes = now.hour * 60 + now.minute
        return self.schedule_active or self.schedule_pending or minutes < 480 or minutes >= 1310

    async def schedule_tick(self, now):
        await self.chime_tick(now)
        # 21:45から準備し、21:50に指定音源、3秒後にランダム音源を重ねる。
        minutes = now.hour * 60 + now.minute
        if (minutes >= 1320 or minutes < 480) and (self.schedule_active or self.schedule_pending):
            if self.schedule_active:
                await self.skip_current(scheduled_end=True)
            else:
                self.schedule_pending = False
                self.finish_scheduled_playback()
        if self.schedule_date != now.date() and not self.schedule_active and not self.schedule_pending:
            self.schedule_started = False
        if 480 <= minutes < 1305 and self.night_finished:
            self.night_finished = False
            self.stopped = False
            self.wake.set()
        if 1305 <= minutes < 1310 and self.schedule_date != now.date():
            self.schedule_date = now.date()
            self.schedule_started = False
            self.schedule_track = Track(0, "毎日の時刻指定", "21:50の指定音源", SCHEDULE_URL)
            self.refresh_prefetch()
        if minutes == 1310 and not self.schedule_started:
            self.schedule_started = True
            self.schedule_date = now.date()
            if self.schedule_track is None:
                self.schedule_track = Track(0, "毎日の時刻指定", "21:50の指定音源", SCHEDULE_URL)
                self.refresh_prefetch()
            self.schedule_pending = True
            self.stopped = True
            self.volume = SCHEDULE_VOLUME
            await self.skip_current()
            self.wake.set()
        elif minutes > 1310 and self.schedule_track and not self.schedule_started:
            task = self.downloads.pop(id(self.schedule_track), None)
            self.schedule_track = None
            if task:
                self.discard_download(task)
        if self.night_blocked(now) and not self.schedule_active and not self.schedule_pending:
            self.stopped = True
            self.night_finished = True
            if self.current:
                await self.skip_current()

    async def chime_tick(self, now):
        slot = (now.date().isoformat(), now.hour, now.minute)
        due = (now.hour, now.minute) == (21, 0) or (
            slot == (CHIME_TEST_DATE, 19, 15))
        if not due or slot in self.chime_done:
            return
        self.chime_done.add(slot)
        self.chime_active = True
        self.chime_idle.clear()
        current, ipc = self.current, self.ipc_path
        paused = False
        try:
            audio = self.choose_sample_voice(CHIME_VOICE_DIR)
            print(f"21時時報: {audio.name}（音量{CHIME_VOLUME}%）")
            if ipc and self.phase == "再生中":
                await self.send_ipc(["set_property", "pause", True])
                paused = True
            await self.run_process([
                self.mpv, "--no-config", "--vid=no", "--ytdl=no", f"--volume={CHIME_VOLUME}",
                "--input-terminal=no", "--", str(audio)
            ])
        finally:
            try:
                if paused and self.current is current and self.ipc_path == ipc:
                    await self.send_ipc(["set_property", "pause", False])
            finally:
                self.chime_active = False
                self.chime_idle.set()

    def choose_sample_voice(self, directory=SAMPLE_VOICE_DIR):
        if not directory.is_dir():
            raise FileNotFoundError(directory)
        files = sorted(path for path in directory.iterdir()
                       if path.is_file() and path.suffix.lower() in AUDIO_EXTENSIONS)
        if not files:
            raise RuntimeError(f"{directory.name} に再生できる音源がありません。")
        return random.choice(files)

    async def play_sample_voice(self, skip=None, volume=SAMPLE_VOICE_VOLUME):
        audio = self.choose_sample_voice()
        print(f"ランダム音源: {audio.name}（音量{volume}%）")
        await self.run_process([
            self.mpv, "--no-config", "--vid=no", "--ytdl=no", f"--volume={volume}",
            "--input-terminal=no", "--", str(audio)
        ], skip=skip)

    async def test_scheduled_sequence(self):
        """Discordに接続せず、準備完了5秒後に試験用音量で試聴する。"""
        print("指定音源を取得・音量調整しています。準備完了後に5秒待って試聴します。終了はCtrl+C。", flush=True)
        track = Track(0, "試聴", "指定音源のテスト", SCHEDULE_URL)
        preparation = asyncio.create_task(self.download_track(track))
        playback = []
        try:
            directory, audio, audio_filter = await preparation
            print(f"準備完了。5秒後に指定音源{TEST_SCHEDULE_VOLUME}%を開始し、{SAMPLE_VOICE_DELAY}秒遅れてランダム音源{TEST_SAMPLE_VOICE_VOLUME}%を重ねて再生します。", flush=True)
            await asyncio.sleep(5)
            playback.append(asyncio.create_task(self.run_process([
                self.mpv, "--no-config", "--vid=no", "--ytdl=no", f"--volume={TEST_SCHEDULE_VOLUME}",
                *(["--af=" + audio_filter] if audio_filter else []),
                "--input-terminal=no", "--", str(audio)
            ])))
            async def delayed_voice():
                await asyncio.sleep(SAMPLE_VOICE_DELAY)
                await self.play_sample_voice(volume=TEST_SAMPLE_VOICE_VOLUME)
            playback.append(asyncio.create_task(delayed_voice()))
            await asyncio.gather(*playback)
        finally:
            for task in playback:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*playback, return_exceptions=True)
            if not preparation.done():
                preparation.cancel()
            await asyncio.gather(preparation, return_exceptions=True)
            if not preparation.cancelled() and preparation.exception() is None:
                preparation.result()[0].cleanup()

    async def schedule_loop(self):
        await self.wait_until_ready()
        while True:
            try:
                await self.schedule_tick(japan_now())
            except Exception as error:
                await self.report_error("時刻指定処理失敗", error, repeat=True)
            await asyncio.sleep(1)

    def finish_scheduled_playback(self):
        self.schedule_active = False
        self.schedule_track = None
        self.stopped = True
        self.night_finished = True
        self.queue_generation += 1
        self.queue.clear()
        self.refresh_prefetch()

    async def playback_loop(self):
        await self.wait_until_ready()
        while True:
            await self.chime_idle.wait()
            self.wake.clear()
            scheduled = self.schedule_pending
            if scheduled:
                track = self.schedule_track
                self.schedule_pending = False
                self.schedule_active = True
                self.volume = SCHEDULE_VOLUME
            else:
                track = None if self.stopped or self.night_blocked() else self.queue.next()
            if track is None:
                await self.wake.wait()
                continue
            self.current = track
            self.skip_event = asyncio.Event()
            self.refresh_prefetch()
            self.phase = "準備中"
            skip_wait = None
            voice_task = None
            downloaded = False
            try:
                await self.update_dashboard()
                await self.say(f"準備中: {track.title[:150]}\n投稿者: {track.user_name}")
                download = self.downloads[id(track)]
                skip_wait = asyncio.create_task(self.skip_event.wait())
                await asyncio.wait({download, skip_wait}, return_when=asyncio.FIRST_COMPLETED)
                if self.skip_event.is_set():
                    raise Skipped()
                directory, audio, audio_filter = download.result()
                downloaded = True
                root = Path(directory.name)
                unique = "discord-music-" + uuid.uuid4().hex
                self.ipc_path = "\\\\.\\pipe\\" + unique if os.name == "nt" else str(root / "mpv.sock")
                if self.skip_event.is_set():
                    raise Skipped()
                await self.update_dashboard()
                await self.say(f"再生開始: {track.title[:150]}\n投稿者: {track.user_name}")
                await self.chime_idle.wait()
                # 準備中の/stopでも現在の曲を保持し、再開まで再生しない。
                while self.stopped and not scheduled and not self.skip_event.is_set():
                    self.wake.clear()
                    await self.wake.wait()
                if self.skip_event.is_set():
                    raise Skipped()
                self.phase = "再生中"
                try:
                    self.history.remember(self.channel_id, track)
                except (sqlite3.Error, OSError) as error:
                    await self.report_error("再生履歴の保存失敗", error, repeat=True)
                if scheduled:
                    async def delayed_voice():
                        await asyncio.sleep(SAMPLE_VOICE_DELAY)
                        try:
                            await self.play_sample_voice(self.skip_event)
                        except Skipped:
                            pass
                        except (RuntimeError, OSError, TimeoutError) as error:
                            await self.report_error("ランダム音源の再生失敗", error)
                    voice_task = asyncio.create_task(delayed_voice())
                await self.run_process([
                    self.mpv, "--no-config", "--vid=no", "--ytdl=no", f"--volume={self.volume}",
                    *(["--af=" + audio_filter] if audio_filter else []),
                    *(["--loop-file=inf"] if scheduled else []),
                    "--input-terminal=no", "--input-ipc-server=" + self.ipc_path, "--", str(audio)
                ], skip=self.skip_event)
            except Skipped:
                pass
            except (RuntimeError, TimeoutError, OSError) as e:
                if not downloaded and not scheduled:
                    self.queue.retry_user = track.user_id
                await self.report_error(f"再生失敗: {track.title[:100]}\n次の予約へ進みます。", e)
            finally:
                if voice_task:
                    voice_task.cancel()
                    await asyncio.gather(voice_task, return_exceptions=True)
                if skip_wait:
                    skip_wait.cancel()
                    await asyncio.gather(skip_wait, return_exceptions=True)
                download = self.downloads.pop(id(track), None)
                if download:
                    self.discard_download(download)
                self.current, self.skip_event, self.ipc_path = None, None, None
                if scheduled:
                    self.finish_scheduled_playback()
                self.phase = "待機中"
                await self.update_dashboard()


CONFIG_PATH = Path(__file__).resolve().with_name("bot_config.json")


def load_settings():
    """両方のBotで共有する設定。--setup指定時だけ再入力します。"""
    settings = {}
    if CONFIG_PATH.exists():
        try:
            settings = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
            if not isinstance(settings, dict):
                raise ValueError()
        except (ValueError, OSError):
            raise ValueError("bot_config.jsonを読み込めません。内容を修正するか、名前を変更してから再起動してください。") from None
    changed = False
    reset = "--setup" in sys.argv[1:]
    channel = settings.get("channel_id")
    if reset or not isinstance(channel, int) or isinstance(channel, bool) or channel <= 0:
        raw = input("音楽受付チャンネルのIDを貼り付けてEnter: ").strip()
        if not raw.isascii() or not raw.isdigit() or int(raw) <= 0:
            raise ValueError("チャンネルIDには数字だけを入力してください。")
        settings["channel_id"] = int(raw)
        changed = True
    token = settings.get("token")
    if reset or not isinstance(token, str) or not token.strip():
        token = getpass.getpass("Botトークンを貼り付けてEnter（入力は表示されません）: ").strip()
        if not token:
            raise ValueError("トークンが空です。")
        settings["token"] = token
        changed = True
    if "queue_channel_id" not in settings:
        settings["queue_channel_id"] = 1559531557348450395
        changed = True
    queue_channel = settings["queue_channel_id"]
    if not isinstance(queue_channel, int) or isinstance(queue_channel, bool) or queue_channel <= 0:
        raise ValueError("bot_config.jsonのqueue_channel_idには正の整数を指定してください。")
    if changed:
        # 同じフォルダの一時ファイルに保存後、置き換えて書き込み途中の破損を防ぐ。
        import tempfile
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=CONFIG_PATH.parent,
                                             prefix=".bot_config_", suffix=".tmp", delete=False) as f:
                temporary = Path(f.name)
                json.dump(settings, f, ensure_ascii=False, indent=2)
                f.write("\n")
            temporary.replace(CONFIG_PATH)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        print("設定をbot_config.jsonに保存しました。次回から入力は不要です。")
        print("このファイルにはトークンが含まれます。他の人に渡したり公開したりしないでください。")
    else:
        print("保存済みの設定を読み込みました。")
    return settings


def main():
    mpv, deno, ffmpeg = executable("mpv"), executable("deno"), executable("ffmpeg")
    if not mpv or not deno or not ffmpeg:
        print("mpv・Deno・FFmpegのいずれかが見つかりません。導入後PowerShellを開き直してください。")
        print("mpv.exe/deno.exe/ffmpeg.exeをこのプログラムと同じフォルダーに置くこともできます。")
        return
    if "--test-schedule" in sys.argv[1:]:
        async def preview():
            client = MusicBot(1, mpv, deno, ffmpeg)
            try:
                await client.test_scheduled_sequence()
            finally:
                await client.close()
        try:
            asyncio.run(preview())
        except KeyboardInterrupt:
            print("試聴を終了しました。")
        except (RuntimeError, OSError, TimeoutError) as error:
            print(f"試聴に失敗しました: {error}")
        return
    try:
        settings = load_settings()
    except (ValueError, OSError) as error:
        print(f"設定の読み込み・保存に失敗しました: {error}")
        return
    channel_id = settings["channel_id"]
    token = settings["token"].strip()
    global QUEUE_CHANNEL_ID
    QUEUE_CHANNEL_ID = settings["queue_channel_id"]
    client = MusicBot(channel_id, mpv, deno, ffmpeg)

    try:
        client.run(token)
    except discord.LoginFailure:
        print("トークンを変更する場合は、起動コマンドの最後に --setup を付けて再起動してください。")
        print("ログインできません。Bot画面で発行したトークンを確認してください。")
    except discord.PrivilegedIntentsRequired:
        print("Developer PortalのBot画面でMessage Content Intentを有効にしてください。")


if __name__ == "__main__":
    if "--test-schedule" in sys.argv[1:]:
        main()
    else:
        from single_instance import run_single_instance
        run_single_instance(main)
