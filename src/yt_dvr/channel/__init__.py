from copy import copy
from jinja2.sandbox import ImmutableSandboxedEnvironment
from typing import Optional, cast, Callable, Any
from urllib import request
from urllib.error import URLError
from urllib.parse import quote
from yt_dlp import YoutubeDL, utils, parse_options
from yt_dvr.config import config, LOG, Retention
import asyncio
import ctypes
import datetime
import ffmpeg
import importlib
import logging
import os
import pathvalidate
import shlex
import sys
import threading

LOG = logging.getLogger("yt-dvr")

if hasattr(sys, "_MEIPASS"):
    FFMPEG_PATH = sys._MEIPASS + "/ffmpeg.exe" # type: ignore
    FFPROBE_PATH = sys._MEIPASS + "/ffprobe.exe" # type: ignore
else:
    FFMPEG_PATH = "ffmpeg"
    FFPROBE_PATH = "ffprobe"

pendingRecheck: Optional[asyncio.Task] = None

async def recheckTask():
    global pendingRecheck
    await asyncio.sleep(10) # TODO: configurable?
    config.offline_recheck_event.set()
    pendingRecheck = None

def queueRecheck():
    global pendingRecheck
    if pendingRecheck is not None: return
    pendingRecheck = asyncio.create_task(recheckTask())

def ctype_async_raise(target_tid, exception):
    ret = ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_long(target_tid), ctypes.py_object(exception))
    # ref: http://docs.python.org/c-api/init.html#PyThreadState_SetAsyncExc
    if ret == 0:
        raise ValueError("Invalid thread ID")
    elif ret > 1:
        # Huh? Why would we notify more than one threads?
        # Because we punch a hole into C level interpreter.
        # So it is better to clean up the mess.
        ctypes.pythonapi.PyThreadState_SetAsyncExc(target_tid, ctypes.c_void_p(0))
        raise SystemError("PyThreadState_SetAsyncExc failed")

class ChatRecorder:
    """
    An abstract class representing a chat recorder for a platform.
    """

    def stop(self):
        """
        Stop a pending chat recording process.
        """
        raise NotImplementedError()

def get_chat_recorder(loop: asyncio.EventLoop, platform: str, url: str, filename: str, info: Optional[dict]) -> Optional[ChatRecorder]:
    """
    Returns a chat recorder for a platform, if available, and starts recording.

    :param platform: The platform to get for
    :param url: The URL to start recording
    :param filename: The file path to save at
    """
    if platform == "Twitch" or platform == "TwitchStream":
        return importlib.import_module(".twitch", "yt_dvr.channel").TwitchChatRecorder(url, filename)
    elif platform == "Youtube":
        try: yt = importlib.import_module(".youtube", "yt_dvr.channel")
        except: return None
        return yt.YoutubeChatRecorder(loop, info, filename)
    elif platform == "Kick":
        try: kick = importlib.import_module(".kick", "yt_dvr.channel")
        except: return None
        return kick.KickChatRecorder(loop, url, filename)
    elif platform == "RumbleEmbed" or platform == "Rumble":
        try: rumble = importlib.import_module(".rumble", "yt_dvr.channel")
        except: return None
        return rumble.RumbleChatRecorder(info, filename)
    return None

class TSState:
    """
    A class holding information for splitting an MPEG-TS stream for transit.
    """
    filename: str
    head: int
    chunks: list[tuple[int, float]]
    running: bool
    video_pid: int | None
    start_pcr: int
    current_pcr: int

    def __init__(self, filename: str):
        self.filename = filename
        self.head = 0
        self.chunks = []
        self.running = True
        self.video_pid = None
        self.start_pcr = 0
        self.current_pcr = 0

    async def run(self):
        while self.running:
            try:
                with open(self.filename, "rb") as file:
                    file.seek(self.head)
                    while True:
                        while file.peek(1)[0] != 0x47 and len(file.peek(1)) >= 1: file.seek(1, os.SEEK_CUR) # look for 'G' byte
                        packet = file.read(188)
                        if len(packet) < 188: break
                        pid = (packet[1] & 0x1F) << 8 | packet[2]
                        if (packet[3] & 0x20) != 0 and packet[4] > 0 and (packet[5] & 0x10) != 0:
                            pcr = (packet[6] << 25 | packet[7] << 17 | packet[8] << 9 | packet[9] << 1 | (packet[10] & 0x80) >> 7) * 300 + ((packet[10] & 0x01) << 8 | packet[11])
                            if self.start_pcr == 0:
                                self.start_pcr = pcr
                                self.current_pcr = pcr
                            if pcr > self.current_pcr and pcr < self.current_pcr + 10000000: self.current_pcr = pcr
                        if file.tell() - 188 - self.head >= 1048576 and (packet[3] & 0x20) != 0 and packet[4] > 0 and (packet[5] & 0x40) != 0: # adaptation field present, RAI set
                        #if file.tell() - 188 - self.head >= 1048576 and (packet[1] & 0x40) != 0 and (pid == 0x0011 or pid == 0x0000): # PUSI set, PID is SDT or PAT
                            self.chunks.append((self.head, (self.current_pcr - self.start_pcr) / 27000000.0))
                            self.head = file.tell() - 188
                    self.head = file.tell()
            except: pass
            await asyncio.sleep(1)

    def generateM3U8(self, duration: str, path: str) -> str:
        retval = "#EXTM3U\n#EXT-X-TARGETDURATION:" + str((self.current_pcr - self.start_pcr) / 27000000.0) + "\n#EXT-X-VERSION:3\n#EXT-X-MEDIA-SEQUENCE:0\n"
        for i, pos in enumerate(self.chunks): retval += "#EXTINF:" + str((self.chunks[i+1][1] if i + 1 < len(self.chunks) else self.current_pcr / 27000000.0) - pos[1]) + "\n" + quote(path) + "?start=" + str(pos[0]) + "&len=" + str((self.chunks[i+1][0] if i + 1 < len(self.chunks) else self.head) - pos[0]) + "\n"
        return retval

class RecordingInfo:
    """
    Information about a live stream. This is derived by platforms to implement
    a recording session.
    """
    platform: str
    channel: str
    title: str
    timestamp: int
    url: str
    filename: str
    chat_filename: Optional[str]
    in_progress: bool

    _ytdlProcess: Optional[threading.Thread]
    _chatRecorder: Optional[ChatRecorder]
    _stop: bool
    _abort: bool
    _healthcheck_lastSize: int
    _tsstate: Optional[TSState]

    def __init__(self, platform: str, channel: str, title: str, timestamp: int, url: str, filename: str, chat_filename: Optional[str], in_progress: bool):
        """
        Creates a base recording object.

        :param platform: The ID of the platform that started the recording
        :param channel: The ID of the channel that is being recorded
        :param title: The title of the video
        :param timestamp: The time the recording started
        :param url: The original URL of the video
        :param filename: The path of the file on disk, relative to saveDir
        :param in_progress: Whether the recording is ongoing
        """
        self.platform = platform
        self.channel = channel
        self.title = title
        self.timestamp = timestamp
        self.url = url
        self.filename = filename
        self.chat_filename = chat_filename
        self.in_progress = in_progress
        self._ytdlProcess = None
        self._chatRecorder = None
        self._stop = False
        self._abort = False
        self._healthcheck_lastSize = 0
        self._tsstate = None

    @classmethod
    def _create_ytdl(cls, loop: asyncio.EventLoop, dl: YoutubeDL, info: dict, getChat: bool, platform: str, channel: str, title: str):
        """
        Internal - Creates a recording for a yt-dl session.

        :param loop: The event loop for the main thread
        :param dl: The yt-dl session that was initialized
        :param info: The info about the video
        :param getChat: Whether to create a chat recorder with the recording
        :param platform: The ID of the platform that started the recording
        :param channel: The ID of the channel that is being recorded
        :param title: The title of the video
        """
        self = RecordingInfo(
            platform, channel, title,
            int(datetime.datetime.now().timestamp()),
            cast(str, info["original_url"]),
            channel + "/" + pathvalidate.sanitize_filename(datetime.datetime.now().isoformat(sep=" ", timespec="seconds").replace(":", "-") + " - " + title + ".ts"),
            channel + "/" + pathvalidate.sanitize_filename(datetime.datetime.now().isoformat(sep=" ", timespec="seconds").replace(":", "-") + " - " + title + ".txt") if getChat is not None else None,
            True)
        try: os.makedirs(config.saveDir + "/" + channel)
        except FileExistsError: pass
        dl.params["outtmpl"] = {"default": config.saveDir + "/" + self.filename} # TODO: proper path and extension
        dl.params["hls_use_mpegts"] = True
        dl.params["wait_for_video"] = (2, 5)
        # fix issue where ffmpeg download can hang forever
        if not "external_downloader_args" in dl.params: dl.params["external_downloader_args"] = {}
        if type(dl.params["external_downloader_args"]) is dict:
            if not "ffmpeg" in dl.params["external_downloader_args"]: dl.params["external_downloader_args"]["ffmpeg"] = []
            if type(dl.params["external_downloader_args"]["ffmpeg"]) is list:
                if not "-rw_timeout" in dl.params["external_downloader_args"]["ffmpeg"]: dl.params["external_downloader_args"]["ffmpeg"].extend(["-rw_timeout", "15000000"])
                if not "-seg_max_retry" in dl.params["external_downloader_args"]["ffmpeg"]: dl.params["external_downloader_args"]["ffmpeg"].extend(["-seg_max_retry", "20"])
        self._ytdlProcess = threading.Thread(target=self._ytdlMain, name=self.filename, args=[dl, loop]) # type: ignore
        self._ytdlProcess.start()
        if getChat: self._chatRecorder = get_chat_recorder(loop, platform, cast(str, info["original_url"]), config.saveDir + "/" + cast(str, self.chat_filename), info)
        loop.call_soon_threadsafe(self._insert_into_db)
        LOG.info(f"Starting recording process (TID {self._ytdlProcess.native_id})")
        return self
    
    def _insert_into_db(self):
        cur = config.db.cursor()
        cur.execute("INSERT INTO videos VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (self.platform, self.channel, self.title, self.timestamp, self.url, self.filename, self.chat_filename, self.in_progress))
        config.db.commit()

    def stop(self):
        """
        Stops a pending recording if in progress, triggering a remux if necessary.
        """
        if self._ytdlProcess is not None:
            self._stop = True
            ctype_async_raise(self._ytdlProcess.ident, KeyboardInterrupt)
            self._ytdlProcess.join()
        if self._chatRecorder is not None: self._chatRecorder.stop()
    
    def abort(self):
        """
        Aborts a pending recording if in progress, skipping remux. This is used
        on server close.
        """
        if self._ytdlProcess is not None:
            self._abort = True
            self._stop = True
            ctype_async_raise(self._ytdlProcess.ident, KeyboardInterrupt)
        if self._chatRecorder is not None: self._chatRecorder.stop()

    def remux(self):
        """
        Remuxes the recording if necessary.
        """
        if self.filename.endswith("." + config.remuxFormat): return
        LOG.info("Remuxing container for " + self.title + " (" + self.filename + ")")
        newname = self.filename.removesuffix(".ts") + "." + config.remuxFormat
        try:
            input = config.saveDir + "/" + self.filename
            if not os.path.exists(input):
                if os.path.exists(input + ".part"): input += ".part"
                elif os.path.exists(input + ".mp4"): input += ".mp4"
                elif os.path.exists(input + ".mp4.part"): input += ".mp4.part"
                else:
                    LOG.error("Could not find file or partial stream at " + input + ", skipping remux")
                    return
            if config.remuxCodecs is not None and not config.remuxCodecs.isEmpty():
                inputInfo = ffmpeg.probe(input, show_streams=True, cmd=FFPROBE_PATH)
                videoCodec: str = "copy"
                videoBitrate: Optional[int] = None
                audioCodec: str = "copy"
                audioBitrate: Optional[int] = None
                for stream in inputInfo["streams"]:
                    if stream["codec_type"] == "video":
                        if config.remuxCodecs.videoCodec is not None: videoCodec = config.remuxCodecs.videoCodec
                        elif config.remuxCodecs.videoBitrate is not None: videoCodec = stream["codec_name"]
                        else: videoCodec = "copy"
                        if config.remuxCodecs.videoBitrate is not None: videoBitrate = config.remuxCodecs.videoBitrate
                        elif config.remuxCodecs.videoCodec is not None:
                            if "bit_rate" in stream and stream["bit_rate"] is not None: videoBitrate = int(stream["bit_rate"]) // 128
                            elif "bit_rate" in inputInfo["format"] and inputInfo["format"]["bit_rate"] is not None: videoBitrate = int(inputInfo["format"]["bit_rate"]) // 128
                            else: videoBitrate = int(float(os.path.getsize(input)) / float(stream["duration"]) / 128)
                        else: videoBitrate = 0
                    elif stream["codec_type"] == "audio":
                        if config.remuxCodecs.audioCodec is not None: audioCodec = config.remuxCodecs.audioCodec
                        elif config.remuxCodecs.audioBitrate is not None: audioCodec = stream["codec_name"]
                        else: audioCodec = "copy"
                        if config.remuxCodecs.audioBitrate is not None: audioBitrate = config.remuxCodecs.audioBitrate
                        elif config.remuxCodecs.audioCodec is not None and "bit_rate" in stream: audioBitrate = int(stream["bit_rate"]) // 128
                        else: audioBitrate = 160 # temp
                if videoBitrate is not None and videoBitrate < 64:
                    opts = {k: v for k, v in config.remuxOptions.items()}
                    opts["crf"] = videoBitrate
                    (ffmpeg
                        .input(filename=input)
                        .output(filename=config.saveDir + "/" + newname, f=config.remuxFormat, vcodec=videoCodec, acodec=audioCodec, ab=audioBitrate, extra_options=opts)).run(cmd=config.ffmpegPath if config.ffmpegPath is not None else FFMPEG_PATH)
                else:
                    (ffmpeg
                        .input(filename=input)
                        .output(filename=config.saveDir + "/" + newname, f=config.remuxFormat, vcodec=videoCodec, b=videoBitrate, acodec=audioCodec, ab=audioBitrate, extra_options=config.remuxOptions)).run(cmd=config.ffmpegPath if config.ffmpegPath is not None else FFMPEG_PATH)
            else:
                (ffmpeg
                    .input(filename=input)
                    .output(filename=config.saveDir + "/" + newname, f=config.remuxFormat, codec="copy", extra_options=config.remuxOptions)).run(cmd=config.ffmpegPath if config.ffmpegPath is not None else FFMPEG_PATH)
            try: os.remove(input)
            except: pass
            self.filename = newname
        except Exception as e:
            LOG.error(e)
    
    def update(self, platform: str | None = None, channel: str | None = None, timestamp: int | None = None):
        """
        Updates the recording status in the database, and remuxes if necessary.
        Provide the original platform/channel/timestamp values if they have
        changed, for identification in the database. (They are not required
        otherwise.)

        This must be called from the main thread.

        :param platform: The original platform for the recording
        :param channel: The original channel for the recording
        :param timestamp: The original timestamp for the recording
        """
        if platform is None: platform = self.platform
        if channel is None: channel = self.channel
        if timestamp is None: timestamp = self.timestamp
        cur = config.db.cursor()
        cur.execute("UPDATE videos SET platform = ?, channel = ?, title = ?, timestamp = ?, url = ?, filename = ?, chat_filename = ?, in_progress = ? WHERE platform = ? AND channel = ? AND timestamp = ?",
                    (self.platform, self.channel, self.title, self.timestamp, self.url, self.filename, self.chat_filename, self.in_progress, platform, channel, timestamp))
        config.db.commit()

    async def delete(self):
        """
        Deletes the recording from disk.

        This must be called from the main thread.
        """
        if self.in_progress: self.abort()
        cur = config.db.cursor()
        cur.execute("DELETE FROM videos WHERE platform = ? AND channel = ? AND timestamp = ?", (self.platform, self.channel, self.timestamp))
        config.db.commit()
        try:
            os.remove(config.saveDir + "/" + self.filename)
            if self.chat_filename is not None: os.remove(config.saveDir + "/" + self.chat_filename)
        except: pass

    def healthcheck(self) -> bool:
        """
        Checks whether the recording process is healthy.

        This should always return true for VODs. Live recordings should check
        whether the recording process is active.

        :returns: Whether the recording is healthy
        """
        if not self.in_progress: return True
        try:
            file = self.filename
            path = ""
            if os.path.isfile(config.saveDir + "/" + file):
                path = config.saveDir + "/" + file
            elif os.path.isfile(config.saveDir + "/" + file + ".part"):
                path = config.saveDir + "/" + file + ".part"
            elif os.path.isfile(config.saveDir + "/" + file.replace(".ts", ".mp4")):
                path = config.saveDir + "/" + file.replace(".ts", ".mp4")
            elif os.path.isfile(config.saveDir + "/" + file.replace(".ts", ".mp4.part")):
                path = config.saveDir + "/" + file.replace(".ts", ".mp4.part")
            elif os.path.isfile(config.saveDir + file + ".mp4.part"):
                path = config.saveDir + "/" + file + ".mp4.part"
            else: return True
            size = os.path.getsize(path)
            ok = self._healthcheck_lastSize == 0 or size > self._healthcheck_lastSize
            self._healthcheck_lastSize = size
            return ok
        except:
            return False
        
    def formatWebhook(self, format: str) -> str:
        """
        Formats a Webhook format string using the current recording info.

        :param format: The format string to insert into
        :returns: The string with the values inserted
        """
        try:
            return ImmutableSandboxedEnvironment().from_string(format).render(
                platform=self.platform.replace("\\", "\\\\").replace('"', '\\"'),
                channel=self.channel.replace("\\", "\\\\").replace('"', '\\"'),
                title=self.title.replace("\\", "\\\\").replace('"', '\\"'),
                timestamp=str(self.timestamp),
                date=datetime.datetime.fromtimestamp(self.timestamp).isoformat(),
                url=self.url.replace("\\", "\\\\").replace('"', '\\"'),
                filename=self.filename.replace("\\", "\\\\").replace('"', '\\"')
            )
        except Exception as e:
            LOG.error("Exception raised in format string:")
            LOG.error(e)
            return ""

    def _dump(self):
        return {
            "platform": self.platform,
            "channel": self.channel,
            "title": self.title,
            "timestamp": self.timestamp,
            "original_url": self.url,
            "path": "/files/" + self.filename,
            "chat_path": "/files/" + self.chat_filename if self.chat_filename is not None else None,
            "in_progress": self.in_progress
        }

    def _ytdlProgress(self, _):
        if self._stop:
            self._stop = False
            raise KeyboardInterrupt()

    def _ytdlMain(self, dl: YoutubeDL, loop: asyncio.EventLoop):
        dl.add_progress_hook(self._ytdlProgress)
        try: dl.download(self.url)
        except: LOG.error("A download error occurred in " + self.title)
        finally:
            dl.close()
            self.in_progress = False
            if config.webhook is not None:
                try:
                    with request.urlopen(request.Request(config.webhook.url, bytes(self.formatWebhook(config.webhook.endedFormat), "utf-8"), {"Content-Type": config.webhook.contentType if config.webhook.contentType is not None else "application/json", "User-Agent": "yt-dvr/1.0"}, method="POST")) as conn: pass
                except URLError as e:
                    LOG.error("Exception raised while sending webhook: %s", str(e))
                    LOG.error("Formatted string: " + self.formatWebhook(config.webhook.endedFormat))
            if self._tsstate is not None: self._tsstate.running = False
            if not self._abort:
                if not self.in_progress and self.filename.endswith(".ts") and config.remuxRecordings:
                    self.remux()
                loop.call_soon_threadsafe(self.update)
            loop.call_soon_threadsafe(queueRecheck)
            self._ytdlProcess = None

    async def _initTSState(self):
        if self._tsstate is not None: return
        file = self.filename
        path = ""
        if os.path.isfile(config.saveDir + "/" + file):
            path = config.saveDir + "/" + file
        elif os.path.isfile(config.saveDir + "/" + file + ".part"):
            path = config.saveDir + "/" + file + ".part"
        elif os.path.isfile(config.saveDir + "/" + file.replace(".ts", ".mp4")):
            path = config.saveDir + "/" + file.replace(".ts", ".mp4")
        elif os.path.isfile(config.saveDir + "/" + file.replace(".ts", ".mp4.part")):
            path = config.saveDir + "/" + file.replace(".ts", ".mp4.part")
        elif os.path.isfile(config.saveDir + file + ".mp4.part"):
            path = config.saveDir + "/" + file + ".mp4.part"
        else: return
        self._tsstate = TSState(path)
        asyncio.create_task(self._tsstate.run())
        await asyncio.sleep(0.5)

class Channel:
    """
    Contains information about a channel to monitor.
    """
    url: str
    getChat: bool
    platform: Optional[str]
    ytdlParams: Optional[dict|str]
    retention: Optional[Retention]
    quality: Optional[str]

    def __init__(self, obj: dict):
        self.url = obj["url"]
        self.getChat = obj["getChat"]
        if "platform" in obj: self.platform = obj["platform"]
        else: self.platform = None
        if "ytdlParams" in obj: self.ytdlParams = obj["ytdlParams"]
        else: self.ytdlParams = None
        if "retention" in obj and obj["retention"] is not None: self.retention = Retention(obj["retention"])
        else: self.retention = None
        if "quality" in obj: self.quality = obj["quality"]
        else: self.quality = None

    def _check_live(self, loop: asyncio.EventLoop, future: asyncio.Future):
        dl = None
        try:
            if type(self.ytdlParams) is str:
                parser, opts, all_urls, ydl_opts = parse_options(shlex.split(self.ytdlParams))
                dl = YoutubeDL(ydl_opts)
            else: dl = YoutubeDL(copy(self.ytdlParams)) # type: ignore
        except:
            loop.call_soon_threadsafe(future.set_result, (False, None))
            return
        if not ("noprogress" in dl.params) and LOG.level > logging.DEBUG: dl.params["noprogress"] = True
        if not ("quiet" in dl.params) and LOG.level > logging.DEBUG: dl.params["quiet"] = True
        if hasattr(sys, "_MEIPASS"):
            dl.params["ffmpeg_location"] = sys._MEIPASS + "/ffmpeg.exe" # type: ignore
            dl.params["js_runtimes"] = {"deno": {"path": sys._MEIPASS + "/deno.exe"}} # type: ignore
        elif config.ffmpegPath is not None: dl.params["ffmpeg_location"] = config.ffmpegPath
        try:
            info = dl.extract_info(self.url, False)
        except utils.DownloadError, utils.UserNotLive:
            dl.close()
            loop.call_soon_threadsafe(future.set_result, (False, None))
            return
        loop.call_soon_threadsafe(future.set_result, (True, (dl, info))) # type: ignore

    async def check_live(self) -> tuple[bool, Any]:
        """
        Checks if the channel is live, and if so, returns some internal metadata
        to pass to download.

        :returns: Whether the channel is live, and if so, an opaque value to pass to `download`
        """
        future = asyncio.Future()
        thread = threading.Thread(target=self._check_live, args=[asyncio.current_task().get_loop(), future]) # type: ignore
        thread.start()
        res = await future
        #print(res)
        thread.join()
        return res
    
    def _download(self, name: str, arg: tuple[YoutubeDL, dict], loop: asyncio.EventLoop, future: asyncio.Future):
        dl, info = arg
        dl.params["format"] = self.quality or "bestvideo+bestaudio"
        try:
            loop.call_soon_threadsafe(future.set_result, RecordingInfo._create_ytdl(loop, dl, info, self.getChat, self.platform or info["extractor_key"], name, info["description"] if info["title"].find("(live)") != -1 else info["title"])) # type: ignore
        except BaseException as e:
            loop.call_soon_threadsafe(future.set_exception, e)

    async def download(self, name: str, live_arg: Any) -> RecordingInfo:
        """
        Attempts to start a recording session for a channel after checking if
        the channel is live.

        :param name: The name of the channel
        :param live_arg: The second parameter returned by check_live
        :param completion: A completion handler to call when the recording finishes
        :returns: A new recording session
        """
        future = asyncio.Future()
        thread = threading.Thread(target=self._download, args=[name, live_arg, asyncio.current_task().get_loop(), future]) # type: ignore
        thread.start()
        res = await future
        #print(res)
        thread.join()
        return res

    def _dump(self) -> dict:
        return {
            "url": self.url,
            "getChat": self.getChat,
            "platform": self.platform,
            "quality": self.quality,
            "retention": self.retention._dump() if self.retention is not None else None,
            "ytdlParams": self.ytdlParams
        }
    
def createChannel(obj: dict) -> Channel:
    url = cast(str, obj["url"])
    if url.find("rumble.com") != -1:
        try: rumble = importlib.import_module(".rumble", "yt_dvr.channel")
        except ImportError as e: print(e); return Channel(obj)
        return rumble.RumbleChannel(obj)
    else: return Channel(obj)

recordings: list[RecordingInfo] = []
