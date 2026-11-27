import asyncio
import os
import shlex
import time
import urllib.parse
from collections import deque
from dataclasses import dataclass, field
from typing import Optional

import discord
import yt_dlp

from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv


# ============================================================
# Configuration
# ============================================================

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")

if not TOKEN:
    raise RuntimeError(
        "DISCORD_TOKEN is missing from the .env file"
    )


FFMPEG_OPTIONS = {
    "before_options": (
        "-reconnect 1 "
        "-reconnect_streamed 1 "
        "-reconnect_delay_max 5"
    ),
    "options": "-vn",
}


YTDLP_OPTIONS = {
    "format": "bestaudio/best",
    "quiet": True,
    "no_warnings": True,
    "default_search": "ytsearch",
    "noplaylist": True,
    "extract_flat": False,
}


# YouTube cookies, to get past the
# "Sign in to confirm you're not a bot" check.
# They are only used to retry a blocked request: with
# cookies, yt-dlp drops the visionos client, the only one
# that currently gets the stream without a PO Token.
# In .env, one of the two:
#   YTDLP_COOKIES_FROM_BROWSER=firefox
#   YTDLP_COOKIES_FROM_BROWSER=firefox:/path/to/profile
#   YTDLP_COOKIES=/path/to/cookies.txt

COOKIES_FROM_BROWSER = os.getenv(
    "YTDLP_COOKIES_FROM_BROWSER"
)

COOKIES_FILE = os.getenv("YTDLP_COOKIES")

COOKIE_OPTIONS: dict = {}

if COOKIES_FROM_BROWSER:

    browser, _, profile = (
        COOKIES_FROM_BROWSER.partition(":")
    )

    COOKIE_OPTIONS["cookiesfrombrowser"] = (
        browser,
        profile or None,
    )

    print(
        f"YouTube cookies from browser: {browser}"
    )

elif COOKIES_FILE:

    COOKIE_OPTIONS["cookiefile"] = COOKIES_FILE

    print(
        f"YouTube cookies from file: {COOKIES_FILE}"
    )


# Seconds after which the bot leaves if it is alone in the channel.
IDLE_TIMEOUT = 60

# How long the stream URL extracted by /play is reused.
# YouTube expires it after a few hours: 10 minutes is a
# safe margin.
STREAM_URL_TTL = 600

# Maximum length of a Discord message.
MESSAGE_LIMIT = 2000

# How far into a playlist to look for the linked video
# (watch?v=…&list=…). Reading is sequential:
# 1000 entries take about 9 seconds.
PLAYLIST_SCAN_LIMIT = 1000

# Margin around the link's index=: YouTube counts
# positions its own way, for example skipping hidden videos.
PLAYLIST_INDEX_SLACK = 10

# How many entries of the YouTube mix to read for autoplay.
AUTOPLAY_MIX_SIZE = 25

# How many already played videos autoplay avoids repeating.
AUTOPLAY_HISTORY = 100

# Maximum number of playlist tracks to queue.
PLAYLIST_LIMIT = 100

# A track that "ends" before this many seconds was never
# played: usually YouTube denied FFmpeg the stream with a
# 403, and discord.py does not report it.
FAST_FAIL_SECONDS = 5

# Attempts per track, with the URL re-extracted each time.
PLAY_ATTEMPTS = 2

# Titles of the placeholders YouTube leaves in playlists.
UNAVAILABLE_TITLES = {
    "[Private video]",
    "[Deleted video]",
}


# ============================================================
# Bot
# ============================================================

class Euterpe(commands.Bot):

    async def setup_hook(self):
        """
        Runs only once at startup, unlike on_ready,
        which runs again on every reconnection.
        """

        try:

            synced = await self.tree.sync()

            print(
                f"Slash commands synced: "
                f"{len(synced)}"
            )

        except Exception as error:

            print(
                "Failed to sync "
                f"slash commands: {error}"
            )


intents = discord.Intents.default()

bot = Euterpe(
    command_prefix="!",
    intents=intents,
)


# ============================================================
# Track model
# ============================================================

@dataclass
class Track:
    title: str
    webpage_url: str
    duration: Optional[int]
    requester: discord.Member
    stream_url: Optional[str] = None
    # HTTP headers yt-dlp used to get stream_url:
    # FFmpeg must present itself the same way.
    stream_headers: dict = field(default_factory=dict)
    stream_expires: float = 0.0
    video_id: Optional[str] = None
    autoplay: bool = False
    attempts: int = 0


    def cached_stream_url(self) -> Optional[str]:
        """
        Returns the already extracted stream URL,
        if it has not expired yet.
        """

        if (
            self.stream_url
            and time.monotonic() < self.stream_expires
        ):
            return self.stream_url

        return None


# ============================================================
# yt-dlp functions
# ============================================================

def ytdlp_extract(
    target: str,
    **overrides,
) -> Optional[dict]:
    """
    Calls yt-dlp without cookies. If YouTube asks to
    confirm this is not a bot and cookies are
    configured, retries the request with cookies.
    """

    options = YTDLP_OPTIONS.copy()
    options.update(overrides)

    try:

        with yt_dlp.YoutubeDL(options) as ydl:
            return ydl.extract_info(
                target,
                download=False,
            )

    except yt_dlp.utils.DownloadError as error:

        if (
            not COOKIE_OPTIONS
            or "not a bot" not in str(error)
        ):
            raise

    print(
        "YouTube is asking for bot verification: "
        "retrying with cookies."
    )

    options.update(COOKIE_OPTIONS)

    with yt_dlp.YoutubeDL(options) as ydl:
        return ydl.extract_info(
            target,
            download=False,
        )


def extract_audio(url: str) -> dict:
    """
    Extracts the metadata and direct URL of the audio stream.
    """

    info = ytdlp_extract(url)

    if not info:
        raise RuntimeError(
            "yt-dlp returned no information."
        )

    if "entries" in info:
        entries = info.get("entries") or []

        if not entries:
            raise RuntimeError(
                "No results found."
            )

        info = entries[0]

    stream_url = info.get("url")

    if not stream_url:
        raise RuntimeError(
            "Audio stream URL not found."
        )

    return {
        "title": info.get(
            "title",
            "Unknown title",
        ),
        "webpage_url": info.get(
            "webpage_url",
            url,
        ),
        "duration": info.get("duration"),
        "url": stream_url,
        "headers": info.get("http_headers") or {},
    }


def resolve_query(query: str) -> dict:
    """
    Resolves a URL or search text into the tracks
    to queue.

    A video opened inside a playlist (watch?v=…&list=…)
    brings the playlist along, from that video onward. If
    the playlist can't be read or the video isn't in it,
    only the video is kept, with a notice for the user.
    """

    link = playlist_link(query)

    if link is None:
        return resolve_target(query)

    try:

        result = resolve_from_video(*link)

    except yt_dlp.utils.DownloadError as error:

        print(f"Playlist not readable: {error}")

        notice = (
            "I can't read the playlist: "
            "adding only the video."
        )

    else:

        if result is not None:
            return result

        notice = (
            "I can't find the video in the playlist "
            f"(I search the first {PLAYLIST_SCAN_LIMIT} "
            "tracks): adding only the video."
        )

    # noplaylist makes yt-dlp read only the video from the link.
    result = resolve_target(query)

    result["notice"] = notice

    return result


def resolve_target(query: str) -> dict:
    """
    Searches and playlists are read in "flat" mode,
    without extracting every video: play_next will
    extract the stream when the track is played.
    A single video is instead fully extracted, and its
    stream URL is returned so it can be reused.

    Returns the playlist title (None if it is not a
    playlist), the tracks, the number of tracks in the
    playlist (if known), whether it was cut at
    PLAYLIST_LIMIT, the position of the first track
    (None when starting from the beginning) and a
    notice for the user (None if not needed).
    """

    is_url = query.startswith(
        (
            "http://",
            "https://",
        )
    )

    target = query

    if not is_url:
        target = f"ytsearch1:{query}"

    info = ytdlp_extract(
        target,
        extract_flat="in_playlist",
        # One extra to know whether the playlist must be cut.
        playlistend=PLAYLIST_LIMIT + 1,
    )

    if not info:
        raise RuntimeError(
            "yt-dlp returned no information."
        )

    if "entries" not in info:

        track = track_info(info)

        if track is None:
            raise RuntimeError(
                "Result URL not found."
            )

        return {
            "playlist": None,
            "tracks": [track],
            "total": 1,
            "truncated": False,
            "start": None,
            "notice": None,
        }

    entries = list(info.get("entries") or [])

    # The cut is decided on the raw entries, before
    # dropping the placeholders.
    truncated = len(entries) > PLAYLIST_LIMIT

    tracks = entries_to_tracks(
        entries[:PLAYLIST_LIMIT]
    )

    if not is_url:

        return {
            "playlist": None,
            "tracks": tracks[:1],
            "total": 1,
            "truncated": False,
            "start": None,
            "notice": None,
        }

    return {
        "playlist": (
            info.get("title")
            or "Untitled playlist"
        ),
        "tracks": tracks,
        # None for mixes, which have no end.
        "total": info.get("playlist_count"),
        "truncated": truncated,
        "start": None,
        "notice": None,
    }


def playlist_link(
    url: str,
) -> Optional[tuple[str, str, Optional[int]]]:
    """
    If the URL is a YouTube video opened inside a
    playlist, returns the video ID, the playlist ID
    and the link's index=, if any.
    """

    parsed = urllib.parse.urlparse(url)

    host = (parsed.hostname or "").removeprefix("www.")

    host = host.removeprefix("m.").removeprefix("music.")

    params = urllib.parse.parse_qs(parsed.query)

    if host == "youtu.be":
        video_id = parsed.path.strip("/")

    elif (
        host == "youtube.com"
        and parsed.path == "/watch"
    ):
        video_id = params.get("v", [""])[0]

    else:
        return None

    list_id = params.get("list", [""])[0]

    if not video_id or not list_id:
        return None

    # Mixes (list=RD…) have no end and no order to
    # follow: autoplay takes care of them.
    if list_id.startswith("RD"):
        return None

    try:
        index = int(params["index"][0])

    except (KeyError, ValueError):
        index = None

    return video_id, list_id, index


def resolve_from_video(
    video_id: str,
    list_id: str,
    index: Optional[int],
) -> Optional[dict]:
    """
    Queues the playlist from the given video onward,
    in playlist order. None if the video is not within
    the first PLAYLIST_SCAN_LIMIT entries.

    With index= in the link, only the stretch around
    that position is read; if the video is not there,
    the search starts from the beginning.
    """

    url = (
        "https://www.youtube.com/playlist"
        f"?list={list_id}"
    )

    windows = []

    if index is not None and index > 0:

        first = max(1, index - PLAYLIST_INDEX_SLACK)

        windows.append(
            (
                first,
                # One extra to know whether it must be cut.
                index
                + PLAYLIST_INDEX_SLACK
                + PLAYLIST_LIMIT,
            )
        )

    windows.append((1, PLAYLIST_SCAN_LIMIT))

    for first, last in windows:

        info = ytdlp_extract(
            url,
            noplaylist=False,
            extract_flat="in_playlist",
            playliststart=first,
            playlistend=last,
        )

        if not info:
            raise RuntimeError(
                "yt-dlp returned no information."
            )

        entries = list(info.get("entries") or [])

        position = next(
            (
                number
                for number, entry in enumerate(entries)
                if entry
                and youtube_id(entry) == video_id
            ),
            None,
        )

        if position is None:

            # Read in full from the start: no point
            # searching further.
            if (
                first == 1
                and len(entries) < last
            ):
                return None

            continue

        raw = entries[
            position : position + PLAYLIST_LIMIT + 1
        ]

        start = first + position

        total = info.get("playlist_count")

        truncated = len(raw) > PLAYLIST_LIMIT or (
            total is not None
            and total > start - 1 + PLAYLIST_LIMIT
        )

        tracks = entries_to_tracks(
            raw[:PLAYLIST_LIMIT]
        )

        return {
            "playlist": (
                info.get("title")
                or "Untitled playlist"
            ),
            "tracks": tracks,
            "total": total,
            "truncated": truncated,
            "start": start,
            "notice": None,
        }

    return None


def entries_to_tracks(entries: list) -> list[dict]:
    """
    Tracks from the "flat" entries of a playlist,
    skipping private or deleted videos: in a playlist
    they remain as placeholders with no content.
    """

    tracks = []

    for entry in entries:

        if not entry:
            continue

        if entry.get("title") in UNAVAILABLE_TITLES:
            continue

        track = track_info(entry)

        if track is not None:
            tracks.append(track)

    if not tracks:
        raise RuntimeError(
            "No results found."
        )

    return tracks


def track_info(info: dict) -> Optional[dict]:
    """
    Metadata of a video, from a full extraction
    or a "flat" entry. None if the URL is missing.
    """

    if info.get("_type") == "url":

        # "Flat" entry: metadata only, no stream.
        webpage_url = (
            info.get("webpage_url")
            or info.get("url")
        )

        stream_url = None

        headers = {}

    else:

        webpage_url = (
            info.get("webpage_url")
            or info.get("original_url")
        )

        stream_url = info.get("url")

        headers = info.get("http_headers") or {}

    if not webpage_url:
        return None

    return {
        "title": info.get(
            "title",
            "Unknown title",
        ),
        "webpage_url": webpage_url,
        "duration": info.get("duration"),
        "stream_url": stream_url,
        "headers": headers,
        "id": youtube_id(info),
    }


def youtube_id(info: dict) -> Optional[str]:
    """
    The video ID if it comes from YouTube, otherwise None.
    "Flat" entries use ie_key, full extractions
    extractor_key.
    """

    extractor = (
        info.get("ie_key")
        or info.get("extractor_key")
    )

    if extractor != "Youtube":
        return None

    return info.get("id")


def find_related(
    video_id: str,
    exclude: set[str],
) -> Optional[dict]:
    """
    Finds the next video the way YouTube's autoplay does,
    by reading the mix generated from the video (list=RD).

    The mix never ends: always limit the entries
    and use "flat" reading.
    """

    info = ytdlp_extract(
        f"https://www.youtube.com/watch"
        f"?v={video_id}&list=RD{video_id}",
        noplaylist=False,
        extract_flat="in_playlist",
        playlistend=AUTOPLAY_MIX_SIZE,
    )

    if not info:
        return None

    for entry in info.get("entries") or []:

        if not entry:
            continue

        entry_id = youtube_id(entry)

        # The mix starts with the video itself.
        if (
            not entry_id
            or entry_id == video_id
            or entry_id in exclude
        ):
            continue

        webpage_url = (
            entry.get("webpage_url")
            or entry.get("url")
        )

        if not webpage_url:
            continue

        return {
            "title": entry.get(
                "title",
                "Unknown title",
            ),
            "webpage_url": webpage_url,
            "duration": entry.get("duration"),
            "id": entry_id,
        }

    return None


def ffmpeg_options(headers: dict) -> dict:
    """
    FFmpeg options with the same HTTP headers yt-dlp
    uses for the stream. YouTube may refuse requests
    from a client it does not recognize.
    """

    options = FFMPEG_OPTIONS.copy()

    user_agent = headers.get("User-Agent")

    others = "".join(
        f"{name}: {value}\r\n"
        for name, value in headers.items()
        if name != "User-Agent"
    )

    extra = ""

    if user_agent:
        extra += (
            f" -user_agent "
            f"{shlex.quote(user_agent)}"
        )

    if others:
        extra += (
            f" -headers "
            f"{shlex.quote(others)}"
        )

    options["before_options"] = (
        options["before_options"] + extra
    )

    return options


def describe_error(error: Exception) -> str:
    """
    Error message for the user: known YouTube cases
    in plain words, everything else as is.
    """

    text = str(error)

    if "not a bot" in text:
        return (
            "YouTube wants confirmation that I'm not a bot. "
            "It needs an account's cookies "
            "(`YTDLP_COOKIES_FROM_BROWSER` in the `.env` file), "
            "or you have to wait for the block to lift."
        )

    if "needs to be reloaded" in text:
        return (
            "YouTube did not provide the stream "
            "(\"The page needs to be reloaded\"). "
            "It happens with the clients yt-dlp uses "
            "when cookies are set."
        )

    return f"`{text}`"


def format_duration(seconds: Optional[int]) -> str:
    """
    Converts seconds to HH:MM:SS or MM:SS.
    """

    if seconds is None:
        return "unknown"

    seconds = int(seconds)

    hours, remainder = divmod(
        seconds,
        3600,
    )

    minutes, seconds = divmod(
        remainder,
        60,
    )

    if hours:
        return (
            f"{hours:02d}:"
            f"{minutes:02d}:"
            f"{seconds:02d}"
        )

    return (
        f"{minutes:02d}:"
        f"{seconds:02d}"
    )


def count_listeners(
    channel: discord.abc.GuildChannel,
) -> int:
    """
    Counts the users in the voice channel, excluding bots.
    """

    count = 0

    for user_id in channel.voice_states:

        if bot.user and user_id == bot.user.id:
            continue

        member = channel.guild.get_member(user_id)

        # Without the members intent a user may be missing
        # from the cache: when in doubt, they are counted.
        if member is not None and member.bot:
            continue

        count += 1

    return count


# ============================================================
# MusicPlayer
# ============================================================

class MusicPlayer:

    def __init__(
        self,
        guild: discord.Guild,
    ):
        self.guild = guild

        self.queue: list[Track] = []

        self.current: Optional[
            Track
        ] = None

        self.volume = 0.25

        self.lock = asyncio.Lock()

        self.idle_task: Optional[
            asyncio.Task
        ] = None

        # When the queue ends, plays a video related to the last one.
        self.autoplay = True

        # Last track started: it seeds autoplay.
        self.last_track: Optional[
            Track
        ] = None

        # True when the track was stopped by a command:
        # not a failure to retry.
        self.user_stopped = False

        # Videos already played, not to be repeated.
        self.history: deque[str] = deque(
            maxlen=AUTOPLAY_HISTORY
        )


    @property
    def voice(self) -> Optional[discord.VoiceClient]:
        """
        The voice connection is always read from discord.py,
        so it stays in sync even if the bot is moved
        or disconnected by hand.
        """

        voice = self.guild.voice_client

        if isinstance(voice, discord.VoiceClient):
            return voice

        return None


    def is_busy(self) -> bool:
        """
        True if a track is playing, paused,
        loading or queued.
        """

        voice = self.voice

        return (
            self.current is not None
            or bool(self.queue)
            or (
                voice is not None
                and (
                    voice.is_playing()
                    or voice.is_paused()
                )
            )
        )


    async def connect(
        self,
        channel: discord.abc.Connectable,
    ):

        voice = self.voice

        if voice and voice.is_connected():

            if voice.channel != channel:
                await voice.move_to(channel)

            return

        if voice:
            # Stale connection: it must be closed
            # before reconnecting.
            await voice.disconnect(force=True)

        await channel.connect()


    async def play_next(self):
        """
        Automatically plays the next track.

        It is called:
        - when /play adds the first track;
        - when a track ends;
        - when a track cannot be played.
        """

        async with self.lock:

            while True:

                voice = self.voice

                if (
                    voice is None
                    or not voice.is_connected()
                ):
                    self.current = None
                    return

                # Another call has already started a track.
                if (
                    voice.is_playing()
                    or voice.is_paused()
                ):
                    return

                if not self.queue:
                    self.current = None

                    related = await self.next_autoplay()

                    # If /play filled the queue in the
                    # meantime, the related track is not needed.
                    if (
                        related is not None
                        and not self.queue
                    ):
                        self.queue.append(related)

                if not self.queue:

                    print(
                        f"[{self.guild.name}] "
                        "Queue finished."
                    )

                    return

                self.current = self.queue.pop(0)

                track = self.current

                loop = asyncio.get_running_loop()

                try:

                    print(
                        f"[{self.guild.name}] "
                        f"Loading: {track.title}"
                    )

                    track.attempts += 1

                    stream_url = track.cached_stream_url()

                    headers = track.stream_headers

                    if stream_url is None:

                        data = await loop.run_in_executor(
                            None,
                            extract_audio,
                            track.webpage_url,
                        )

                        stream_url = data["url"]

                        headers = data["headers"]

                    # /stop or /skip while loading:
                    # the track must be dropped.
                    if self.current is not track:
                        continue

                    voice = self.voice

                    if (
                        voice is None
                        or not voice.is_connected()
                    ):
                        self.current = None
                        return

                    ffmpeg_source = (
                        discord.FFmpegPCMAudio(
                            stream_url,
                            **ffmpeg_options(headers),
                        )
                    )

                    source = (
                        discord.PCMVolumeTransformer(
                            ffmpeg_source,
                            volume=self.volume,
                        )
                    )


                    started = time.monotonic()


                    def after(error):
                        """
                        Runs in discord.py's audio thread:
                        here we only read data, the player
                        state is changed on the loop.
                        """

                        played = time.monotonic() - started

                        if error:
                            print(
                                f"[{self.guild.name}] "
                                f"FFmpeg error: {error}"
                            )
                        else:
                            print(
                                f"[{self.guild.name}] "
                                f"Finished: {track.title}"
                            )

                        # user_stopped must be read now: before
                        # the loop runs the coroutine,
                        # play_next might already reset it.
                        retry = self.failed_at_once(
                            track,
                            played,
                        )

                        future = (
                            asyncio.run_coroutine_threadsafe(
                                self.track_finished(
                                    track,
                                    retry,
                                ),
                                loop,
                            )
                        )


                        def handle_result(f):

                            try:
                                f.result()

                            except Exception as exc:
                                print(
                                    f"[{self.guild.name}] "
                                    f"play_next error: {exc}"
                                )


                        future.add_done_callback(
                            handle_result
                        )


                    self.user_stopped = False

                    voice.play(
                        source,
                        after=after,
                    )

                    self.last_track = track

                    # A retry is already in the history.
                    if (
                        track.video_id
                        and track.attempts == 1
                    ):
                        self.history.append(
                            track.video_id
                        )

                    print(
                        f"[{self.guild.name}] "
                        f"▶ {track.title} "
                        f"(volume "
                        f"{self.volume * 100:.0f}%)"
                    )

                    return

                except Exception as error:

                    print(
                        f"[{self.guild.name}] "
                        f"Playback error for "
                        f"'{track.title}': {error}"
                    )

                    self.current = None

                    continue


    async def track_finished(
        self,
        track: Track,
        retry: bool,
    ):
        """
        Runs on the loop when a track ends: puts the
        track to retry back in the queue, then moves
        on to the next one.
        """

        # If /stop or /skip removed it in the meantime,
        # the track must not be retried.
        if retry and self.current is track:

            # Stream denied: retry with a freshly
            # extracted URL and headers.
            track.stream_url = None
            track.stream_headers = {}

            self.queue.insert(0, track)

            print(
                f"[{self.guild.name}] "
                f"Stream did not play, "
                f"retrying: {track.title}"
            )

        await self.play_next()


    def failed_at_once(
        self,
        track: Track,
        played: float,
    ) -> bool:
        """
        True if the track ended too soon to have been
        played, and attempts remain. FFmpeg does not
        report its errors to discord.py, so a denied
        stream looks just like a finished track.
        """

        if self.user_stopped:
            return False

        if played >= FAST_FAIL_SECONDS:
            return False

        if track.attempts >= PLAY_ATTEMPTS:
            return False

        # A track that really is this short is not an error.
        if (
            track.duration is not None
            and track.duration < FAST_FAIL_SECONDS
        ):
            return False

        return True


    async def next_autoplay(self) -> Optional[Track]:
        """
        Looks for a video related to the last track played.
        Returns None if autoplay is off or finds
        nothing new.
        """

        seed = self.last_track

        if (
            not self.autoplay
            or seed is None
            or seed.video_id is None
        ):
            return None

        print(
            f"[{self.guild.name}] "
            f"Autoplay after: {seed.title}"
        )

        loop = asyncio.get_running_loop()

        try:

            info = await loop.run_in_executor(
                None,
                find_related,
                seed.video_id,
                set(self.history),
            )

        except Exception as error:

            print(
                f"[{self.guild.name}] "
                f"Autoplay error: {error}"
            )

            return None

        # /stop, /leave or /autoplay off
        # arrived during the search.
        if (
            info is None
            or not self.autoplay
            or self.last_track is not seed
        ):
            return None

        return Track(
            title=info["title"],
            webpage_url=info["webpage_url"],
            duration=info.get("duration"),
            requester=self.guild.me,
            video_id=info["id"],
            autoplay=True,
        )


    def skip(self) -> bool:
        """
        Skips the current track, even if paused
        or loading. Returns False if there was
        nothing to skip.
        """

        self.user_stopped = True

        voice = self.voice

        if voice and (
            voice.is_playing()
            or voice.is_paused()
        ):
            voice.stop()
            return True

        if self.current is not None:
            # Loading: play_next will drop it.
            self.current = None
            return True

        return False


    async def stop(self):

        self.queue.clear()

        self.current = None

        self.user_stopped = True

        # Without a seed, autoplay does not restart
        # when the stopped track ends.
        self.last_track = None

        voice = self.voice

        if voice and (
            voice.is_playing()
            or voice.is_paused()
        ):
            voice.stop()


    def reset(self):
        """
        Clears the player state after a disconnection.
        """

        self.queue.clear()

        self.current = None

        self.last_track = None

        self.user_stopped = True

        self.history.clear()

        self.cancel_idle_timer()


    async def disconnect(self):

        self.reset()

        voice = self.voice

        if voice:
            await voice.disconnect(force=True)


    # --------------------------------------------------------
    # Leaving an empty channel
    # --------------------------------------------------------

    def cancel_idle_timer(self):

        if (
            self.idle_task
            and not self.idle_task.done()
        ):
            self.idle_task.cancel()

        self.idle_task = None


    def check_alone(self):
        """
        Starts the leave timer if nobody is left in the
        channel, and cancels it if someone comes back.
        """

        voice = self.voice

        if (
            voice is None
            or not voice.is_connected()
        ):
            self.cancel_idle_timer()
            return

        if count_listeners(voice.channel) > 0:
            self.cancel_idle_timer()
            return

        if (
            self.idle_task is None
            or self.idle_task.done()
        ):
            self.idle_task = asyncio.create_task(
                self.leave_when_idle()
            )


    async def leave_when_idle(self):

        await asyncio.sleep(IDLE_TIMEOUT)

        voice = self.voice

        if (
            voice is None
            or not voice.is_connected()
            or count_listeners(voice.channel) > 0
        ):
            return

        print(
            f"[{self.guild.name}] "
            "Channel empty: leaving."
        )

        # Otherwise disconnect() would cancel
        # this very task halfway.
        self.idle_task = None

        await self.disconnect()


# ============================================================
# Per-server players
# ============================================================

players: dict[
    int,
    MusicPlayer
] = {}


def get_player(
    guild: discord.Guild,
) -> MusicPlayer:

    if guild.id not in players:
        players[guild.id] = MusicPlayer(
            guild
        )

    return players[guild.id]


# ============================================================
# Voice channel checks
# ============================================================

def same_channel_error(
    interaction: discord.Interaction,
    player: MusicPlayer,
) -> Optional[str]:
    """
    Only people in the bot's channel can control it.
    """

    voice = player.voice

    if (
        voice is None
        or not voice.is_connected()
    ):
        return (
            "I'm not connected to "
            "a voice channel."
        )

    user_voice = interaction.user.voice

    if (
        user_voice is None
        or user_voice.channel != voice.channel
    ):
        return (
            "You must be in my voice channel "
            "to use this command."
        )

    return None


def move_error(
    player: MusicPlayer,
    channel: discord.abc.GuildChannel,
) -> Optional[str]:
    """
    Prevents pulling the bot away from a channel
    where it is playing for someone else.
    """

    voice = player.voice

    if (
        voice
        and voice.is_connected()
        and voice.channel != channel
        and player.is_busy()
        and count_listeners(voice.channel) > 0
    ):
        return (
            f"I'm already playing in "
            f"**{voice.channel.name}**."
        )

    return None


# ============================================================
# Events
# ============================================================

@bot.event
async def on_ready():

    print(
        f"Logged in as {bot.user}."
    )


@bot.event
async def on_voice_state_update(
    member: discord.Member,
    before: discord.VoiceState,
    after: discord.VoiceState,
):

    player = players.get(member.guild.id)

    if player is None:
        return

    if (
        bot.user
        and member.id == bot.user.id
        and after.channel is None
    ):
        # Bot disconnected, possibly by hand by a moderator.
        player.reset()
        return

    player.check_alone()


# ============================================================
# /join
# ============================================================

@bot.tree.command(
    name="join",
    description="Joins your voice channel.",
)
@app_commands.guild_only()
async def join(
    interaction: discord.Interaction,
):

    if not interaction.user.voice:

        await interaction.response.send_message(
            "You must be connected to "
            "a voice channel.",
            ephemeral=True,
        )

        return


    channel = interaction.user.voice.channel

    player = get_player(
        interaction.guild
    )


    error = move_error(
        player,
        channel,
    )

    if error:

        await interaction.response.send_message(
            error,
            ephemeral=True,
        )

        return


    await interaction.response.defer()


    try:

        await player.connect(channel)

    except Exception as error:

        await interaction.followup.send(
            f"Error while connecting: "
            f"`{error}`"
        )

        return


    await interaction.followup.send(
        f"Connected to **{channel.name}**."
    )


# ============================================================
# /play
# ============================================================

@bot.tree.command(
    name="play",
    description="Plays a YouTube URL or searches for a song.",
)
@app_commands.guild_only()
@app_commands.describe(
    query="YouTube URL or text to search for",
)
async def play(
    interaction: discord.Interaction,
    query: str,
):

    if not interaction.user.voice:

        await interaction.response.send_message(
            "You must be connected to "
            "a voice channel.",
            ephemeral=True,
        )

        return


    channel = interaction.user.voice.channel

    player = get_player(
        interaction.guild
    )


    error = move_error(
        player,
        channel,
    )

    if error:

        await interaction.response.send_message(
            error,
            ephemeral=True,
        )

        return


    await interaction.response.defer()


    try:

        await player.connect(channel)


        loop = asyncio.get_running_loop()

        result = await loop.run_in_executor(
            None,
            resolve_query,
            query,
        )


        stream_expires = (
            time.monotonic()
            + STREAM_URL_TTL
        )

        tracks = [
            Track(
                title=info["title"],
                webpage_url=info["webpage_url"],
                duration=info.get("duration"),
                requester=interaction.user,
                stream_url=info["stream_url"],
                stream_headers=info["headers"],
                stream_expires=stream_expires,
                video_id=info["id"],
            )
            for info in result["tracks"]
        ]


        was_idle = not player.is_busy()


        first_position = len(player.queue) + 1

        player.queue.extend(tracks)

        last_position = len(player.queue)


        track = tracks[0]


        # The link's playlist could not be used.
        if result["notice"]:
            notice = f"\nℹ️ {result['notice']}"
        else:
            notice = ""


        if result["playlist"]:

            start = result["start"]

            if start is not None and start > 1:
                origin = f", starting from track {start}"
            else:
                origin = ""

            lines = [
                f"📃 Playlist **{result['playlist']}**: "
                f"{len(tracks)} tracks added to the queue"
                f"{origin}."
            ]

            if result["truncated"]:

                if result["total"]:
                    size = f"has {result['total']} tracks"
                else:
                    size = "is longer"

                if origin:
                    which = "next"
                else:
                    which = "first"

                lines.append(
                    f"The playlist {size}: only the "
                    f"{which} {PLAYLIST_LIMIT} were queued."
                )

            if was_idle:
                lines.append(
                    f"▶️ Now playing: **{track.title}**"
                )
            else:
                lines.append(
                    f"Positions: `{first_position}`"
                    f"–`{last_position}`"
                )

            await interaction.followup.send(
                "\n".join(lines)
            )

        elif was_idle:

            await interaction.followup.send(
                f"▶️ Now playing: "
                f"**{track.title}**\n"
                f"Duration: "
                f"`{format_duration(track.duration)}`"
                f"{notice}"
            )

        else:

            await interaction.followup.send(
                f"➕ Added to the queue: "
                f"**{track.title}**\n"
                f"Duration: "
                f"`{format_duration(track.duration)}`\n"
                f"Position: `{last_position}`"
                f"{notice}"
            )


        if was_idle:
            await player.play_next()


    except Exception as error:

        await interaction.followup.send(
            f"Error while adding "
            f"the track: {describe_error(error)}"
        )


# ============================================================
# /pause
# ============================================================

@bot.tree.command(
    name="pause",
    description="Pauses playback.",
)
@app_commands.guild_only()
async def pause(
    interaction: discord.Interaction,
):

    player = get_player(
        interaction.guild
    )


    error = same_channel_error(
        interaction,
        player,
    )

    if error:

        await interaction.response.send_message(
            error,
            ephemeral=True,
        )

        return


    if not player.voice.is_playing():

        await interaction.response.send_message(
            "Nothing is "
            "playing right now.",
            ephemeral=True,
        )

        return


    player.voice.pause()

    await interaction.response.send_message(
        "⏸️ Playback paused."
    )


# ============================================================
# /resume
# ============================================================

@bot.tree.command(
    name="resume",
    description="Resumes playback.",
)
@app_commands.guild_only()
async def resume(
    interaction: discord.Interaction,
):

    player = get_player(
        interaction.guild
    )


    error = same_channel_error(
        interaction,
        player,
    )

    if error:

        await interaction.response.send_message(
            error,
            ephemeral=True,
        )

        return


    if not player.voice.is_paused():

        await interaction.response.send_message(
            "Playback is not paused.",
            ephemeral=True,
        )

        return


    player.voice.resume()

    await interaction.response.send_message(
        "▶️ Playback resumed."
    )


# ============================================================
# /skip
# ============================================================

@bot.tree.command(
    name="skip",
    description="Skips the current track.",
)
@app_commands.guild_only()
async def skip(
    interaction: discord.Interaction,
):

    player = get_player(
        interaction.guild
    )


    error = same_channel_error(
        interaction,
        player,
    )

    if error:

        await interaction.response.send_message(
            error,
            ephemeral=True,
        )

        return


    if not player.skip():

        await interaction.response.send_message(
            "Nothing is "
            "playing right now.",
            ephemeral=True,
        )

        return


    await interaction.response.send_message(
        "⏭️ Track skipped."
    )


# ============================================================
# /queue
# ============================================================

@bot.tree.command(
    name="queue",
    description="Shows the playback queue.",
)
@app_commands.guild_only()
async def queue_command(
    interaction: discord.Interaction,
):

    player = get_player(
        interaction.guild
    )


    if (
        not player.current
        and not player.queue
    ):

        await interaction.response.send_message(
            "The queue is empty.",
            ephemeral=True,
        )

        return


    lines = []


    if player.current:

        lines.append(
            f"▶️ **Now playing:** "
            f"{player.current.title}"
        )


    if player.queue:

        lines.append("")
        lines.append("**Queue:**")

        length = len("\n".join(lines))


        for index, track in enumerate(
            player.queue,
            start=1,
        ):

            line = (
                f"`{index}.` "
                f"{track.title} "
                f"— `{format_duration(track.duration)}`"
            )

            # Room reserved for the final line
            # "… and N more tracks."
            if (
                length + len(line) + 1
                > MESSAGE_LIMIT - 50
            ):

                remaining = (
                    len(player.queue)
                    - index
                    + 1
                )

                lines.append(
                    f"… and {remaining} more tracks."
                )

                break

            lines.append(line)

            length += len(line) + 1


    await interaction.response.send_message(
        "\n".join(lines)
    )


# ============================================================
# /nowplaying
# ============================================================

@bot.tree.command(
    name="nowplaying",
    description="Shows the track currently playing.",
)
@app_commands.guild_only()
async def nowplaying(
    interaction: discord.Interaction,
):

    player = get_player(
        interaction.guild
    )


    if not player.current:

        await interaction.response.send_message(
            "Nothing is "
            "playing right now.",
            ephemeral=True,
        )

        return


    if player.current.autoplay:
        origin = "🔁 Autoplay"
    else:
        origin = (
            f"Requested by: "
            f"{player.current.requester.mention}"
        )


    await interaction.response.send_message(
        f"🎵 **{player.current.title}**\n"
        f"Duration: "
        f"`{format_duration(player.current.duration)}`\n"
        f"{origin}"
    )


# ============================================================
# /autoplay
# ============================================================

@bot.tree.command(
    name="autoplay",
    description="When the queue ends, plays a related video, like YouTube.",
)
@app_commands.guild_only()
@app_commands.describe(
    enabled="Leave empty to toggle the current state",
)
async def autoplay(
    interaction: discord.Interaction,
    enabled: Optional[bool] = None,
):

    player = get_player(
        interaction.guild
    )


    if player.voice and player.voice.is_connected():

        error = same_channel_error(
            interaction,
            player,
        )

        if error:

            await interaction.response.send_message(
                error,
                ephemeral=True,
            )

            return


    if enabled is None:
        enabled = not player.autoplay

    player.autoplay = enabled


    if enabled:

        await interaction.response.send_message(
            "🔁 Autoplay on: when the queue ends, "
            "a related video starts."
        )

    else:

        await interaction.response.send_message(
            "Autoplay off."
        )


# ============================================================
# /volume
# ============================================================

@bot.tree.command(
    name="volume",
    description="Sets the volume from 0 to 100 percent.",
)
@app_commands.guild_only()
@app_commands.describe(
    volume="Volume from 0 to 100",
)
async def volume(
    interaction: discord.Interaction,
    volume: app_commands.Range[int, 0, 100],
):

    player = get_player(
        interaction.guild
    )


    # From outside the channel it can only be preset
    # while the bot is not connected.
    if player.voice and player.voice.is_connected():

        error = same_channel_error(
            interaction,
            player,
        )

        if error:

            await interaction.response.send_message(
                error,
                ephemeral=True,
            )

            return


    player.volume = volume / 100


    if (
        player.voice
        and player.voice.source
        and isinstance(
            player.voice.source,
            discord.PCMVolumeTransformer,
        )
    ):

        player.voice.source.volume = (
            player.volume
        )


    await interaction.response.send_message(
        f"🔊 Volume set to "
        f"**{volume}%**."
    )


# ============================================================
# /stop
# ============================================================

@bot.tree.command(
    name="stop",
    description="Stops playback and clears the queue.",
)
@app_commands.guild_only()
async def stop(
    interaction: discord.Interaction,
):

    player = get_player(
        interaction.guild
    )


    error = same_channel_error(
        interaction,
        player,
    )

    if error:

        await interaction.response.send_message(
            error,
            ephemeral=True,
        )

        return


    await player.stop()

    await interaction.response.send_message(
        "⏹️ Playback stopped "
        "and queue cleared."
    )


# ============================================================
# /leave
# ============================================================

@bot.tree.command(
    name="leave",
    description="Leaves the voice channel.",
)
@app_commands.guild_only()
async def leave(
    interaction: discord.Interaction,
):

    player = get_player(
        interaction.guild
    )


    error = same_channel_error(
        interaction,
        player,
    )

    if error:

        await interaction.response.send_message(
            error,
            ephemeral=True,
        )

        return


    await player.disconnect()

    await interaction.response.send_message(
        "👋 I left the voice channel."
    )


# ============================================================
# Startup
# ============================================================

bot.run(TOKEN)
