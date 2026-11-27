# Euterpe

A music bot for Discord. It plays the audio of YouTube videos in voice channels:
a link, a playlist or the first result of a search. Each server gets its own
queue. When the queue runs out, it keeps going with related tracks, like
YouTube's autoplay.

It is written in Python with [discord.py](https://github.com/Rapptz/discord.py),
and uses [yt-dlp](https://github.com/yt-dlp/yt-dlp) to read YouTube and FFmpeg
to stream the audio.

## Features

- **Links and searches.** `/play` takes a URL or plain text. With text, it plays
  the first YouTube result.
- **Playlists.** A playlist link queues its tracks in order, up to 100.
- **Videos inside a playlist.** A `watch?v=…&list=…` link queues the playlist
  starting from that video, as YouTube does. If the playlist can't be read, only
  the video is played.
- **Autoplay.** When the queue is empty, a video related to the last track
  starts. It comes from the mix YouTube generates for that video, and the bot
  avoids tracks it played recently.
- **One channel at a time.** Only people in the bot's channel can control it,
  and nobody can pull it away from a channel where it is playing for others.
- **Automatic leave.** If the bot is left alone in the channel, it leaves after
  60 seconds.
- **Denied streams.** If YouTube refuses the stream and the track stops right
  away, the bot extracts a fresh URL and tries once more.

## Commands

All commands are slash commands and only work in servers.

| Command | What it does |
|---|---|
| `/join` | Joins your voice channel |
| `/play query` | Plays a YouTube URL or searches the text; queues it if music is already playing |
| `/pause` | Pauses playback |
| `/resume` | Resumes playback |
| `/skip` | Skips the current track, even while paused or loading |
| `/queue` | Shows the current track and the queue |
| `/nowplaying` | Shows the current track, and who requested it or whether autoplay picked it |
| `/autoplay [enabled]` | Turns autoplay on or off; without the argument it toggles it |
| `/volume volume` | Sets the volume from 0 to 100 (25 at startup) |
| `/stop` | Stops the music and clears the queue |
| `/leave` | Leaves the voice channel |

`/pause`, `/resume`, `/skip`, `/stop` and `/leave` require you to be in the
bot's channel. `/volume` and `/autoplay` can be used from outside only while the
bot is not connected.

## Requirements

- Python 3.10 or newer (developed with Python 3.14)
- FFmpeg installed and on the `PATH`
- A Discord application with a bot

## Installation

```sh
git clone <repo-url> Euterpe
cd Euterpe

python -m venv .venv
.venv/bin/pip install -r requirements.txt
```

On Arch Linux, FFmpeg is installed with `sudo pacman -S ffmpeg`.

The dependencies in `requirements.txt` are:

- `discord.py`, the bot library;
- `yt-dlp`, to read YouTube;
- `PyNaCl` and `davey`, for the voice connection and its encryption (DAVE,
  which Discord requires);
- `python-dotenv`, to read the `.env` file.

## Creating the bot on Discord

1. In the [Discord Developer Portal](https://discord.com/developers/applications),
   create a new application and copy the token from the **Bot** section.
2. No *Privileged Gateway Intents* are needed: the bot only uses the default
   ones.
3. In **OAuth2 → URL Generator**, select the `bot` and `applications.commands`
   scopes and the **View Channels**, **Connect** and **Speak** permissions.
4. Open the generated URL and add the bot to your server.

## Configuration

Copy the template and fill in the token:

```sh
cp .env.example .env
```

The `.env` file looks like this:

```env
DISCORD_TOKEN=your-bot-token

# Optional: YouTube cookies, one of the two
YTDLP_COOKIES_FROM_BROWSER=firefox
# YTDLP_COOKIES=/path/to/cookies.txt
```

`.env` and cookie files are excluded from git: never commit them.

### YouTube cookies

Sometimes YouTube blocks requests with the message *"Sign in to confirm you're
not a bot"*. With the cookies of a logged-in account, the bot retries the
blocked request.

- `YTDLP_COOKIES_FROM_BROWSER` reads them from a browser: `firefox`, `chrome`,
  `chromium` and so on. For a specific profile, use
  `firefox:/path/to/profile`.
- `YTDLP_COOKIES` uses a `cookies.txt` file in Netscape format.

Cookies are used **only** when YouTube blocks a request, not always. With
cookies, yt-dlp drops the client that currently gets the stream without a
PO Token, and some videos stop playing.

## Running

```sh
.venv/bin/python bot.py
```

On startup the bot syncs its slash commands and prints how many it registered.
On a newly added server, the commands may take a few minutes to show up.

The bot logs to the terminal what it loads, plays and finishes, with the server
name in square brackets.

## Settings

A few constants at the top of `bot.py` control the bot's behavior:

| Constant | Value | Meaning |
|---|---|---|
| `IDLE_TIMEOUT` | 60 | Seconds alone in the channel before leaving |
| `STREAM_URL_TTL` | 600 | Seconds for which the stream URL extracted by `/play` is reused |
| `PLAYLIST_LIMIT` | 100 | Maximum number of tracks queued from a playlist |
| `PLAYLIST_SCAN_LIMIT` | 1000 | How far into a playlist to look for the linked video |
| `PLAYLIST_INDEX_SLACK` | 10 | Margin around the link's `index=` when looking for the video |
| `AUTOPLAY_MIX_SIZE` | 25 | Entries of the YouTube mix read to pick the related track |
| `AUTOPLAY_HISTORY` | 100 | Recent videos that autoplay avoids repeating |
| `FAST_FAIL_SECONDS` | 5 | A track that ends sooner than this is treated as never started |
| `PLAY_ATTEMPTS` | 2 | Attempts per track, with a fresh URL each time |

## Notes and limitations

- **Long playlists are read in order.** YouTube serves a playlist in pages, so
  reaching track 600 means paging through the first six. A link without
  `index=`, such as those from the Share button, can take up to about 9 seconds.
- **Mixes** (`list=RD…`) are not queued: they have no end, and autoplay already
  provides what comes next.
- **Private or deleted videos** in a playlist are skipped.
- **Stream URLs expire.** That's why the stream of a queued track is extracted
  only when its turn comes.
- Without the `members` intent, people missing from the bot's cache are counted
  as present in the channel: when in doubt, the bot stays.

## Structure

All the code is in `bot.py`, split into sections:

- **Configuration**: token, cookies and constants.
- **yt-dlp functions**:
  - `resolve_query` decides what to queue;
  - `extract_audio` extracts the stream when it's time to play it;
  - `find_related` picks the autoplay track.
- **`Track`**: a queued track.
- **`MusicPlayer`**: one per server, with the queue and playback, plus autoplay
  and the automatic leave.
- **Events and slash commands.**

## License

Copyright (C) 2026 lonelyobserver0

Euterpe is free software, released under the
[GNU General Public License v3.0](LICENSE). You may use, study, modify and
redistribute it, but any modified version you distribute must stay under the
same license, with its source code available.
