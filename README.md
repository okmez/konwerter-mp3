# Konwerter MP3

Mały program na Windowsa do zamiany filmów z YouTube na MP3. Wklejasz linki, klikasz „Konwertuj” i dostajesz pliki
nazwane tytułami filmów. Zawsze w tym samym formacie: 44100 Hz, 128 kbps stałe, stereo.

Możesz wziąć cały film albo wyciąć kawałek: podajesz sekundę startu, długość i ewentualnie fade in / fade out.
Przed zapisem da się to odsłuchać, z pauzą i przewijaniem. Linki można też wczytać z pliku tekstowego.

## Gotowy program

„Konwerter MP3.exe” leży w głównym katalogu repo. Pobierasz, uruchamiasz, nic nie trzeba instalować. Start trwa kilka sekund.

## Uruchomienie

Potrzebny Python 3.13.

```
pip install -r requirements.txt
python konwerter_mp3.pyw
```

ffmpeg instaluje się sam razem z pakietem `imageio-ffmpeg`.

## Budowanie exe

```
pip install pyinstaller
pyinstaller --onefile --windowed --name "Konwerter MP3" --icon icon.ico --add-data "icon.ico;." ^
  --collect-submodules yt_dlp --collect-all imageio_ffmpeg --collect-all customtkinter konwerter_mp3.pyw
```

## Uwaga

Pobieraj tylko to, do czego masz prawo. YouTube czasem zmienia zasady albo blokuje pobieranie, wtedy pomaga nowsza wersja
`yt-dlp` albo chwila przerwy.

Autor: okmez
