# DJ Sona

DJ Sona sends audio to Discord voice channels. Each server has its own queue, volume and playback settings.

## Playing music

1. Give the bot View Channel, Connect, Speak, Send Messages and Embed Links permissions.
2. Join a voice channel and run `/testaudio` to hear a four-second tone.
3. Type a title in `/play` to see up to five YouTube suggestions. Pick a suggestion, paste a link, or submit the text directly for a YouTube search. Use `spotify:Alan Walker Faded` for Spotify suggestions or `sc:Alan Walker Faded` for SoundCloud.
4. Use `/np` to open the player. **Previous** returns to the last track and puts the current one next in the queue. **Loop** cycles through track, queue and off. **Volume** accepts 0–100. The two speaker buttons change volume by ten percentage points.
5. Use `/help` for commands. The bot disconnects after three idle minutes unless `/247` is enabled.

Spotify supplies track metadata. DJ Sona looks up matching audio on YouTube or SoundCloud, so recordings can differ. Set SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET for catalog access. When search is unavailable, the bot can still read public track links through oEmbed and search by title. Albums and playlists require Spotify API access and import up to 50 tracks.

Recordings are downloaded temporarily before playback, with a 128 MiB limit and an 80-second preparation timeout. Live audio is streamed. For title searches DJ Sona tries up to three YouTube matches before checking SoundCloud. Use `yt:artist title` to restrict the search to YouTube. A selected suggestion or direct video link plays only that video, even if its URL contains a mix ID. Paste a YouTube playlist URL to queue multiple tracks.

## Windows

Set BOT_TOKEN in mbot/.env using .env.example as a template. Run one instance from the repository root.

```powershell
.\.venv\Scripts\python.exe -m pip install -r mbot\requirements.txt
.\.venv\Scripts\python.exe mbot\run.py
```

FFmpeg is resolved from FFMPEG_PATH, PATH or imageio-ffmpeg. The sender encodes stereo 48 kHz PCM as Opus. The diagnostic reports audio frames, peak amplitude, UDP writes and errors, and DAVE readiness. A successful write confirms transmission from the host only.

## Hosting

On Railway use mbot as the service root with Dockerfile and `python run.py`. Set BOT_TOKEN and point MUSIC_DB_PATH at a persistent volume. The local database defaults to mbot/music_stats.db. Avoid running two instances on the same token.

Public sources are used by default. Optional cookie settings require YTDL_USE_COOKIES=1. Keep .env, cookies.txt and logs private.

## Offline tests

```powershell
Set-Location mbot
..\.venv\Scripts\python.exe -m unittest discover -s tests -v
```
