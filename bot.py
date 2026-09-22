import asyncio
import os
import time
from collections import deque
from dataclasses import dataclass
from typing import Optional

import discord
import yt_dlp

from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv


# ============================================================
# Configurazione
# ============================================================

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")

if not TOKEN:
    raise RuntimeError(
        "Variabile DISCORD_TOKEN mancante nel file .env"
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


# Secondi dopo cui il bot esce se resta da solo nel canale.
IDLE_TIMEOUT = 60

# Per quanto tempo l'URL di stream estratto da /play viene
# riusato. YouTube lo fa scadere dopo alcune ore: 10 minuti
# sono un margine prudente.
STREAM_URL_TTL = 600

# Lunghezza massima di un messaggio Discord.
MESSAGE_LIMIT = 2000

# Quante voci del mix YouTube leggere per l'autoplay.
AUTOPLAY_MIX_SIZE = 25

# Quanti video già suonati l'autoplay evita di ripetere.
AUTOPLAY_HISTORY = 100


# ============================================================
# Bot
# ============================================================

class Euterpe(commands.Bot):

    async def setup_hook(self):
        """
        Eseguito una sola volta all'avvio, a differenza di
        on_ready che si ripete a ogni riconnessione.
        """

        try:

            synced = await self.tree.sync()

            print(
                f"Slash commands sincronizzati: "
                f"{len(synced)}"
            )

        except Exception as error:

            print(
                "Errore sincronizzazione "
                f"slash command: {error}"
            )


intents = discord.Intents.default()

bot = Euterpe(
    command_prefix="!",
    intents=intents,
)


# ============================================================
# Modello traccia
# ============================================================

@dataclass
class Track:
    title: str
    webpage_url: str
    duration: Optional[int]
    requester: discord.Member
    stream_url: Optional[str] = None
    stream_expires: float = 0.0
    video_id: Optional[str] = None
    autoplay: bool = False


    def cached_stream_url(self) -> Optional[str]:
        """
        Restituisce l'URL di stream già estratto,
        se non è ancora scaduto.
        """

        if (
            self.stream_url
            and time.monotonic() < self.stream_expires
        ):
            return self.stream_url

        return None


# ============================================================
# Funzioni yt-dlp
# ============================================================

def extract_audio(url: str) -> dict:
    """
    Estrae informazioni e URL diretto dello stream audio.
    """

    options = YTDLP_OPTIONS.copy()

    with yt_dlp.YoutubeDL(options) as ydl:
        info = ydl.extract_info(
            url,
            download=False,
        )

    if not info:
        raise RuntimeError(
            "yt-dlp non ha restituito informazioni."
        )

    if "entries" in info:
        entries = info.get("entries") or []

        if not entries:
            raise RuntimeError(
                "Nessun risultato trovato."
            )

        info = entries[0]

    stream_url = info.get("url")

    if not stream_url:
        raise RuntimeError(
            "URL dello stream audio non trovato."
        )

    return {
        "title": info.get(
            "title",
            "Titolo sconosciuto",
        ),
        "webpage_url": info.get(
            "webpage_url",
            url,
        ),
        "duration": info.get("duration"),
        "url": stream_url,
    }


def resolve_query(query: str) -> dict:
    """
    Risolve un URL o un testo di ricerca nei metadati
    della traccia.

    Ricerche e playlist vengono lette in modalità "flat",
    senza estrarre ogni video: lo stream lo estrarrà
    play_next al momento della riproduzione.
    Un singolo video viene invece estratto per intero,
    e il suo URL di stream viene restituito per essere
    riusato.
    """

    options = YTDLP_OPTIONS.copy()
    options["extract_flat"] = "in_playlist"

    target = query

    if not query.startswith(
        (
            "http://",
            "https://",
        )
    ):
        target = f"ytsearch1:{query}"

    with yt_dlp.YoutubeDL(options) as ydl:
        info = ydl.extract_info(
            target,
            download=False,
        )

    if not info:
        raise RuntimeError(
            "yt-dlp non ha restituito informazioni."
        )

    if "entries" in info:
        entries = list(info.get("entries") or [])

        if not entries:
            raise RuntimeError(
                "Nessun risultato trovato."
            )

        info = entries[0]

    if info.get("_type") == "url":

        # Voce "flat": solo metadati, niente stream.
        webpage_url = (
            info.get("webpage_url")
            or info.get("url")
        )

        stream_url = None

    else:

        webpage_url = (
            info.get("webpage_url")
            or info.get("original_url")
        )

        stream_url = info.get("url")

    if not webpage_url:
        raise RuntimeError(
            "URL del risultato non trovato."
        )

    return {
        "title": info.get(
            "title",
            "Titolo sconosciuto",
        ),
        "webpage_url": webpage_url,
        "duration": info.get("duration"),
        "stream_url": stream_url,
        "id": youtube_id(info),
    }


def youtube_id(info: dict) -> Optional[str]:
    """
    ID del video se viene da YouTube, altrimenti None.
    Le voci "flat" usano ie_key, le estrazioni complete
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
    Trova il prossimo video come fa l'autoplay di YouTube,
    leggendo il mix generato a partire dal video (list=RD).

    Il mix non ha fine: vanno sempre limitate le voci
    e usata la lettura "flat".
    """

    options = YTDLP_OPTIONS.copy()
    options["noplaylist"] = False
    options["extract_flat"] = "in_playlist"
    options["playlistend"] = AUTOPLAY_MIX_SIZE

    with yt_dlp.YoutubeDL(options) as ydl:
        info = ydl.extract_info(
            f"https://www.youtube.com/watch"
            f"?v={video_id}&list=RD{video_id}",
            download=False,
        )

    if not info:
        return None

    for entry in info.get("entries") or []:

        if not entry:
            continue

        entry_id = youtube_id(entry)

        # Il mix comincia dal video stesso.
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
                "Titolo sconosciuto",
            ),
            "webpage_url": webpage_url,
            "duration": entry.get("duration"),
            "id": entry_id,
        }

    return None


def format_duration(seconds: Optional[int]) -> str:
    """
    Converte i secondi in HH:MM:SS oppure MM:SS.
    """

    if seconds is None:
        return "sconosciuta"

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
    Conta gli utenti nel canale vocale, escludendo i bot.
    """

    count = 0

    for user_id in channel.voice_states:

        if bot.user and user_id == bot.user.id:
            continue

        member = channel.guild.get_member(user_id)

        # Senza l'intent members un utente può mancare
        # dalla cache: nel dubbio viene contato.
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

        # A fine coda suona un video correlato all'ultimo.
        self.autoplay = True

        # Ultima traccia partita: è il seme dell'autoplay.
        self.last_track: Optional[
            Track
        ] = None

        # Video già suonati, da non ripetere.
        self.history: deque[str] = deque(
            maxlen=AUTOPLAY_HISTORY
        )


    @property
    def voice(self) -> Optional[discord.VoiceClient]:
        """
        La connessione vocale viene sempre letta da discord.py,
        così resta allineata anche se il bot viene spostato
        o disconnesso a mano.
        """

        voice = self.guild.voice_client

        if isinstance(voice, discord.VoiceClient):
            return voice

        return None


    def is_busy(self) -> bool:
        """
        Vero se c'è una traccia in riproduzione, in pausa,
        in caricamento o in coda.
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
            # Connessione rimasta appesa: va chiusa
            # prima di potersi riconnettere.
            await voice.disconnect(force=True)

        await channel.connect()


    async def play_next(self):
        """
        Riproduce automaticamente la prossima traccia.

        La funzione viene chiamata:
        - quando /play aggiunge la prima traccia;
        - quando una traccia termina;
        - quando una traccia non può essere riprodotta.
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

                # Un'altra chiamata ha già avviato una traccia.
                if (
                    voice.is_playing()
                    or voice.is_paused()
                ):
                    return

                if not self.queue:
                    self.current = None

                    related = await self.next_autoplay()

                    # Se nel frattempo /play ha riempito
                    # la coda, il correlato non serve.
                    if (
                        related is not None
                        and not self.queue
                    ):
                        self.queue.append(related)

                if not self.queue:

                    print(
                        f"[{self.guild.name}] "
                        "Coda terminata."
                    )

                    return

                self.current = self.queue.pop(0)

                track = self.current

                loop = asyncio.get_running_loop()

                try:

                    print(
                        f"[{self.guild.name}] "
                        f"Caricamento: {track.title}"
                    )

                    stream_url = track.cached_stream_url()

                    if stream_url is None:

                        data = await loop.run_in_executor(
                            None,
                            extract_audio,
                            track.webpage_url,
                        )

                        stream_url = data["url"]

                    # /stop o /skip durante il caricamento:
                    # la traccia va scartata.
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
                            **FFMPEG_OPTIONS,
                        )
                    )

                    source = (
                        discord.PCMVolumeTransformer(
                            ffmpeg_source,
                            volume=self.volume,
                        )
                    )


                    def after(error):

                        if error:
                            print(
                                f"[{self.guild.name}] "
                                f"Errore FFmpeg: {error}"
                            )
                        else:
                            print(
                                f"[{self.guild.name}] "
                                f"Terminata: {track.title}"
                            )

                        future = (
                            asyncio.run_coroutine_threadsafe(
                                self.play_next(),
                                loop,
                            )
                        )


                        def handle_result(f):

                            try:
                                f.result()

                            except Exception as exc:
                                print(
                                    f"[{self.guild.name}] "
                                    f"Errore play_next: {exc}"
                                )


                        future.add_done_callback(
                            handle_result
                        )


                    voice.play(
                        source,
                        after=after,
                    )

                    self.last_track = track

                    if track.video_id:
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
                        f"Errore riproduzione "
                        f"'{track.title}': {error}"
                    )

                    self.current = None

                    continue


    async def next_autoplay(self) -> Optional[Track]:
        """
        Cerca il video correlato all'ultima traccia suonata.
        Restituisce None se l'autoplay è spento o non trova
        niente di nuovo.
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
            f"Autoplay dopo: {seed.title}"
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
                f"Errore autoplay: {error}"
            )

            return None

        # /stop, /leave o /autoplay off
        # arrivati durante la ricerca.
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
        Salta la traccia corrente, anche se in pausa
        o in caricamento. Restituisce False se non
        c'era niente da saltare.
        """

        voice = self.voice

        if voice and (
            voice.is_playing()
            or voice.is_paused()
        ):
            voice.stop()
            return True

        if self.current is not None:
            # In caricamento: play_next la scarterà.
            self.current = None
            return True

        return False


    async def stop(self):

        self.queue.clear()

        self.current = None

        # Senza seme l'autoplay non riparte
        # quando la traccia fermata termina.
        self.last_track = None

        voice = self.voice

        if voice and (
            voice.is_playing()
            or voice.is_paused()
        ):
            voice.stop()


    def reset(self):
        """
        Svuota lo stato del player dopo una disconnessione.
        """

        self.queue.clear()

        self.current = None

        self.last_track = None

        self.history.clear()

        self.cancel_idle_timer()


    async def disconnect(self):

        self.reset()

        voice = self.voice

        if voice:
            await voice.disconnect(force=True)


    # --------------------------------------------------------
    # Uscita automatica dal canale vuoto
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
        Avvia il timer di uscita se nel canale non resta
        nessuno, e lo annulla se qualcuno rientra.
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
            "Canale vuoto: esco."
        )

        # Altrimenti disconnect() cancellerebbe
        # questo stesso task a metà.
        self.idle_task = None

        await self.disconnect()


# ============================================================
# Player per server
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
# Controlli sui canali vocali
# ============================================================

def same_channel_error(
    interaction: discord.Interaction,
    player: MusicPlayer,
) -> Optional[str]:
    """
    Solo chi è nel canale del bot può controllarlo.
    """

    voice = player.voice

    if (
        voice is None
        or not voice.is_connected()
    ):
        return (
            "Non sono collegato a "
            "un canale vocale."
        )

    user_voice = interaction.user.voice

    if (
        user_voice is None
        or user_voice.channel != voice.channel
    ):
        return (
            "Devi essere nel mio canale vocale "
            "per usare questo comando."
        )

    return None


def move_error(
    player: MusicPlayer,
    channel: discord.abc.GuildChannel,
) -> Optional[str]:
    """
    Impedisce di portare via il bot da un canale
    dove sta suonando per qualcun altro.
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
            f"Sto già suonando in "
            f"**{voice.channel.name}**."
        )

    return None


# ============================================================
# Eventi
# ============================================================

@bot.event
async def on_ready():

    print(
        f"Connesso come {bot.user}."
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
        # Bot disconnesso, anche a mano da un moderatore.
        player.reset()
        return

    player.check_alone()


# ============================================================
# /join
# ============================================================

@bot.tree.command(
    name="join",
    description="Entra nel tuo canale vocale.",
)
@app_commands.guild_only()
async def join(
    interaction: discord.Interaction,
):

    if not interaction.user.voice:

        await interaction.response.send_message(
            "Devi essere collegato a "
            "un canale vocale.",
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
            f"Errore durante la connessione: "
            f"`{error}`"
        )

        return


    await interaction.followup.send(
        f"Connesso a **{channel.name}**."
    )


# ============================================================
# /play
# ============================================================

@bot.tree.command(
    name="play",
    description="Riproduce un URL YouTube o cerca una canzone.",
)
@app_commands.guild_only()
@app_commands.describe(
    query="URL YouTube oppure testo da cercare",
)
async def play(
    interaction: discord.Interaction,
    query: str,
):

    if not interaction.user.voice:

        await interaction.response.send_message(
            "Devi essere collegato a "
            "un canale vocale.",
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

        info = await loop.run_in_executor(
            None,
            resolve_query,
            query,
        )


        track = Track(
            title=info["title"],
            webpage_url=info["webpage_url"],
            duration=info.get("duration"),
            requester=interaction.user,
            stream_url=info["stream_url"],
            stream_expires=(
                time.monotonic()
                + STREAM_URL_TTL
            ),
            video_id=info["id"],
        )


        was_idle = not player.is_busy()


        player.queue.append(track)


        position = len(player.queue)


        if was_idle:

            await interaction.followup.send(
                f"▶️ Riproduzione: "
                f"**{track.title}**\n"
                f"Durata: "
                f"`{format_duration(track.duration)}`"
            )

            await player.play_next()

        else:

            await interaction.followup.send(
                f"➕ Aggiunto alla coda: "
                f"**{track.title}**\n"
                f"Durata: "
                f"`{format_duration(track.duration)}`\n"
                f"Posizione: `{position}`"
            )


    except Exception as error:

        await interaction.followup.send(
            f"Errore durante l'aggiunta "
            f"della traccia: `{error}`"
        )


# ============================================================
# /pause
# ============================================================

@bot.tree.command(
    name="pause",
    description="Mette in pausa la riproduzione.",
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
            "Non c'è nessuna traccia "
            "in riproduzione.",
            ephemeral=True,
        )

        return


    player.voice.pause()

    await interaction.response.send_message(
        "⏸️ Riproduzione in pausa."
    )


# ============================================================
# /resume
# ============================================================

@bot.tree.command(
    name="resume",
    description="Riprende la riproduzione.",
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
            "La riproduzione non è in pausa.",
            ephemeral=True,
        )

        return


    player.voice.resume()

    await interaction.response.send_message(
        "▶️ Riproduzione ripresa."
    )


# ============================================================
# /skip
# ============================================================

@bot.tree.command(
    name="skip",
    description="Salta la traccia corrente.",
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
            "Non c'è nessuna traccia "
            "in riproduzione.",
            ephemeral=True,
        )

        return


    await interaction.response.send_message(
        "⏭️ Traccia saltata."
    )


# ============================================================
# /queue
# ============================================================

@bot.tree.command(
    name="queue",
    description="Mostra la coda di riproduzione.",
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
            "La coda è vuota.",
            ephemeral=True,
        )

        return


    lines = []


    if player.current:

        lines.append(
            f"▶️ **In riproduzione:** "
            f"{player.current.title}"
        )


    if player.queue:

        lines.append("")
        lines.append("**Coda:**")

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

            # Spazio riservato alla riga finale
            # "… e altre N tracce."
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
                    f"… e altre {remaining} tracce."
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
    description="Mostra la traccia attualmente in riproduzione.",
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
            "Non c'è nessuna traccia "
            "in riproduzione.",
            ephemeral=True,
        )

        return


    if player.current.autoplay:
        origin = "🔁 Autoplay"
    else:
        origin = (
            f"Richiesta da: "
            f"{player.current.requester.mention}"
        )


    await interaction.response.send_message(
        f"🎵 **{player.current.title}**\n"
        f"Durata: "
        f"`{format_duration(player.current.duration)}`\n"
        f"{origin}"
    )


# ============================================================
# /autoplay
# ============================================================

@bot.tree.command(
    name="autoplay",
    description="A fine coda suona un video correlato, come YouTube.",
)
@app_commands.guild_only()
@app_commands.describe(
    attivo="Lascia vuoto per invertire lo stato attuale",
)
async def autoplay(
    interaction: discord.Interaction,
    attivo: Optional[bool] = None,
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


    if attivo is None:
        attivo = not player.autoplay

    player.autoplay = attivo


    if attivo:

        await interaction.response.send_message(
            "🔁 Autoplay attivato: a fine coda "
            "parte un video correlato."
        )

    else:

        await interaction.response.send_message(
            "Autoplay disattivato."
        )


# ============================================================
# /volume
# ============================================================

@bot.tree.command(
    name="volume",
    description="Imposta il volume dal 0 al 100 percento.",
)
@app_commands.guild_only()
@app_commands.describe(
    volume="Volume da 0 a 100",
)
async def volume(
    interaction: discord.Interaction,
    volume: app_commands.Range[int, 0, 100],
):

    player = get_player(
        interaction.guild
    )


    # Da fuori canale si può solo preimpostarlo
    # quando il bot non è connesso.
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
        f"🔊 Volume impostato al "
        f"**{volume}%**."
    )


# ============================================================
# /stop
# ============================================================

@bot.tree.command(
    name="stop",
    description="Ferma la riproduzione e svuota la coda.",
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
        "⏹️ Riproduzione fermata "
        "e coda svuotata."
    )


# ============================================================
# /leave
# ============================================================

@bot.tree.command(
    name="leave",
    description="Esce dal canale vocale.",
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
        "👋 Ho lasciato il canale vocale."
    )


# ============================================================
# Avvio
# ============================================================

bot.run(TOKEN)
