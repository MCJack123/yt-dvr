# yt-dvr
A service to automatically record livestreams from many platforms, backed by [yt-dlp](https://github.com/yt-dlp/yt-dlp).

yt-dvr supports downloading livestreams from [any site supported by yt-dlp](https://github.com/yt-dlp/yt-dlp/blob/master/supportedsites.md). It also supports recording chat for the following services:
- Twitch
- YouTube
- Kick
- Rumble

Channels are automatically pinged at a specified frequency, and recorded if they are live. Recordings are handled by yt-dlp, supporting hundreds of platforms, with specific support for certain platform features (e.g. chat).

A small web interface is served via Quart, for basic video playback and service configuration. An external media server is recommended if media organization is important - the interface is only meant for limited usage and is not optimized for multiple users, sorting, etc.

## Install
Built executables can be found under Releases on the right. To use these, simply run the program and go to the URL displayed in the console window. It is recommended to put the program in its own folder, as it places config files and downloads next to itself.

yt-dvr is also available on PyPI:

```sh
pip install yt-dvr
```

Requires Python (any recent version will do, no idea how old). You will also need a working copy of FFmpeg installed. Deno is required if recording YouTube streams.

Install requirements from `requirements.txt`: `pip install -r requirements.txt`.

## Configuration
yt-dvr is configured with a JSON file at `$YTDVR_CONFIG` (default `ytdvr_config.json`). The config file contains the following keys:

- `saveDir`: The directory to store recordings in.
- `serverPort`: The port to host the internal server on.
- `serverSubpath`: A path to prepend to links in the internal server, in case the server is reverse proxied to a subpath.
- `defaultRetention`: An object containing keys indicating the maximum amounts to keep of a certain channel by default. Files will be deleted when any of the retention counts are hit, starting with the oldest. Null values mean the category is ignored/infinity - if all are null, files will never be deleted.
  - `count`: The maximum number of recordings to keep.
  - `time`: The maximum age of a recording, in days.
  - `size`: The maximum cumulative file size, in megabytes.
- `globalRetention`: Similar to `defaultRetention`, but applies to all videos altogether.
- `pollInterval`: The number of seconds to wait between live checks.
  - There is an additional poll 10 seconds after any channel goes offline to catch brief internet connection interruptions. This interval is not configurable (yet).
- `remuxRecordings`: Whether to remux recordings after finishing. (Recordings are saved as MPEG-TS for streaming.)
- `remuxFormat`: If remuxing is enabled, the (FFmpeg) format to remux to.
- `logLevel`: The logging level as defined by [Python `logging`](https://docs.python.org/3/library/logging.html#logging-levels) (string)
- `ffmpegPath`: The path to an FFmpeg binary to use, or `null` to find one on the system.
- `webhook`: Options for sending status updates to a webhook. Either `null` or an object containing the following fields (all required unless otherwise specified):
  - `url`: The URL to send POST requests to.
  - `startedFormat`: The format string (see below) specifying the message to send on recording start.
  - `endedFormat`: The format string (see below) specifying the message to send on recording end.
  - `contentType`: (Optional) The `Content-Type` header to send, defaults to `application/json` if unset.
- `remuxOptions`: A dictionary of extra options to pass to FFmpeg when remuxing. Defaults to the equivalent of `-movflags +faststart -y -loglevel ${config.logLevel} -hide_banner`.
- `remuxCodecs`: If present, the recording will be re-encoded during the remux step. This is a dictionary with the following options (all optional):
  - `videoCodec`: The codec for the video stream. If missing, will be same as source if a bitrate is specified, otherwise the stream will be copied without re-encoding.
  - `videoBitrate`: The bitrate for the video stream, in kbps or CRF if <= 63. If missing, will be set to source average bitrate.
  - `audioCodec`: The codec for the audio stream. If missing, will be same as source if a bitrate is specified, otherwise the stream will be copied without re-encoding.
  - `audioBitrate`: The bitrate for the audio stream, in kbps. If missing, will be set to source bitrate.
- `channels`: An object containing channel names and options to record, with the following channel options (optional unless otherwise specified):
  - `url`: The URL to record (required)
    - For YouTube channels, this should be in the format `https://www.youtube.com/@<channel>/live`
  - `getChat`: Whether to download chat automatically (only supported on some platforms) (required, default false)
  - `platform`: An override for platform support (TODO: is this necessary?)
  - `quality`: The yt-dlp quality format to record at (default `bestaudio+bestvideo`)
  - `retention`: An alternate retention configuration for this channel only - if set it overrides the defaults completely
  - `ytdlParams`: An string containing parameters to pass to yt-dlp, in CLI flag format (quotes can be used for parameters with spaces)
    - Previous versions used a JSON object instead - this is deprecated and the web interface will no longer accept this format

Webhook format strings use the [Jinja](https://jinja.palletsprojects.com/en/stable/templates/) templating engine. In short, it will replace any field below wrapped in `{{ }}` with the described value:
- `{{ platform }}`: The platform of the channel
- `{{ channel }}`: The name of the channel
- `{{ title }}`: The title of the stream
- `{{ timestamp }}`: The UNIX timestamp when recording started
- `{{ date }}`: The ISO 8601-formatted date when recording started
- `{{ url }}`: The URL of the stream
- `{{ filename }}`: The name of the file recorded on disk

All values have backslashes and double quotes automatically escaped. See the Jinja docs for information on all of the formatting options available.

These settings can be configured through the web interface.

The video database is stored in a SQLite database stored at `$YTDVR_DB`, default `ytdvr.db`.

## Running
Run `python -m yt_dvr`.

The web interface is hosted at `http://localhost:6334` by default. The URL will be printed to the console.

A Dockerfile is also provided for use in a Docker container. Use the `/api/healthcheck` endpoint to make sure the server, downloads and scanning are working.

### PyInstaller packaging
Install `yt-dlp[default]` for EJS support. Download FFmpeg (static) and Deno to `build`.

```sh
pyinstaller src/yt_dvr/__main__.py -F -p src --collect-submodules yt_dvr --add-binary build\ffmpeg.exe:. --add-binary build\deno.exe:. --collect-all curl_cffi --collect-all kickpython --collect-all dateutil --collect-all pytchat-ng --collect-all ld_eventsource
```

## License
yt-dvr is licensed under the GNU Affero General Public License v3.0. You are allowed to host, modify and redistribute this code at will, as long as source code is always provided, including by public server hosts.
