# DJ Sona

Bot nadaje muzykę na kanale głosowym Discorda jako DJ Sona. Nie korzysta z mikrofonu komputera. Każdy serwer ma własną kolejkę.

## Pierwsze odtworzenie

1. Nadaj botowi uprawnienia do wyświetlania kanału, łączenia, mówienia, wysyłania wiadomości i osadzania linków.
2. Dołącz do zwykłego kanału głosowego i wpisz `/testaudio`. Przez cztery sekundy powinien być słyszalny ton.
3. Uruchom `/play url:Beethoven Moonlight Sonata` lub podaj link. Prefiks `sc:` wyszukuje na SoundCloud. Spotify dostarcza metadane do wyszukiwania na YouTube. Albumy i playlisty Spotify wymagają konfiguracji API. Limit wynosi 50 utworów na żądanie.
4. Użyj przycisków lub `/pause`, `/resume`, `/skip`, `/stop` i `/leave`. Pełną listę pokazuje `/help`. Po 3 minutach bezczynności bot opuszcza kanał, chyba że włączono `/247`.

## Windows

Z katalogu głównego projektu, po uzupełnieniu BOT_TOKEN w mbot/.env według .env.example, uruchom jedną instancję.

```powershell
.\.venv\Scripts\python.exe -m pip install -r mbot\requirements.txt
.\.venv\Scripts\python.exe mbot\run.py
```

FFmpeg jest wyszukiwany kolejno przez FFMPEG_PATH, PATH i pakiet imageio-ffmpeg. Discord otrzymuje dźwięk PCM 48 kHz stereo po zakodowaniu do Opus przez discord.py. Bot wymaga dostępu do sieci, w tym UDP do serwerów głosowych. Jeśli słychać ton, a muzyki nie, sprawdź głośność przez `/volume` i dostępność nagrania na hoście.

## Hosting

Railway używa katalogu mbot, Dockerfile i polecenia `python run.py`. Ustaw BOT_TOKEN w usłudze i MUSIC_DB_PATH na trwałym woluminie. Docker Compose używa mbot/.env oraz mbot/data. Lokalnie domyślna baza to mbot/music_stats.db. Nie uruchamiaj dwóch kopii bota na jednym tokenie.

Domyślnie bot korzysta z publicznych źródeł. Opcjonalne ustawienia cookies wymagają YTDL_USE_COOKIES=1. Nie publikuj plików .env, cookies.txt ani logów.

## Testy offline

```powershell
Set-Location mbot
..\.venv\Scripts\python.exe -m unittest discover -s tests -v
```
