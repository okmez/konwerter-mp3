"""
Konwerter MP3: linki z YouTube na pliki MP3 (cały film albo wycięty fragment z fade in/out).
MP3 stereo 44100 Hz, stały bitrate 128 kbps.

Wymaga: pip install customtkinter yt-dlp imageio-ffmpeg pillow
"""
import array
import ctypes
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
import wave
import webbrowser
from ctypes import wintypes
from pathlib import Path
from tkinter import filedialog, font as tkfont, messagebox

for _name in ("stdout", "stderr"):  # exe bez konsoli nie ma tych strumieni, a biblioteki potrafią coś do nich wypisać
    if getattr(sys, _name) is None:
        setattr(sys, _name, open(os.devnull, "w", encoding="utf-8"))

import customtkinter as ctk
yt_dlp = None  # ładowany w tle, żeby okno pojawiło się od razu
def load_ytdlp():
    global yt_dlp
    try:
        import yt_dlp as module
        yt_dlp = module
    except ImportError:
        pass

CONFIG = Path(os.environ.get("APPDATA", Path.home())) / "KonwerterMP3.json"
HINT = "Wklej link do filmu. „Cały film” konwertuje całość, po odznaczeniu wytniesz fragment."
HELP = """Konwerter MP3

Zamienia filmy z YouTube na pliki MP3 (44100 Hz, 128 kbps stałe, stereo). Plik dostaje nazwę od tytułu filmu.

- Wklej link w wiersz. "+ Dodaj film" dodaje kolejny wiersz, krzyżyk usuwa. Całą listę linków możesz wczytać z pliku .txt.
- "Cały film (bez cięcia)": zaznaczone konwertuje całość. Odznacz, żeby podać start i długość.
- Fade in i fade out ustawisz u góry (dla wszystkich) albo w wierszu. 0 wyłącza.
- Przycisk ▶ albo numer wiersza odsłuchuje fragment. Sterowanie odsłuchem jest u góry: pauza, graj, stop, początek, końcówka i suwak.
- Folder zapisu wybierasz u góry, potem "Konwertuj".

Pobieraj tylko to, do czego masz prawo. Jeśli YouTube chwilowo blokuje pobieranie, odczekaj i spróbuj później.
"""


NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


BG = "#1C2220"


FIELD = "#262E2B"


LINE = "#38423E"


KEY = "#3E4A45"


TEXT = "#ECE8DD"


TEXT_HOVER = "#CFCBBF"


MUTED = "#9BA59E"


# Kolor oznacza wyłącznie stan, jak dioda w sprzęcie. stan wiersza -> (tło kafelka, kolor napisu)
STATES = {
    "empty": (FIELD, MUTED),
    "ready": (KEY, TEXT),
    "busy": ("#F0B24A", "#1B1608"),
    "done": ("#86C9A0", "#0F2017"),
    "fail": ("#E8695C", "#2A0D09"),
}


SPEC = (("Format", "MP3"), ("Częstotliwość", "44100 Hz"), ("Tryb bitrate'u", "Stała"),
        ("Jakość", "128 kbps"), ("Kanały", "Stereo"))


def resource(name):
    return Path(getattr(sys, "_MEIPASS", Path(__file__).parent)) / name


DOWNLOAD_TRIES = 8  # ile razy próbować, gdy YouTube odpowiada 403
BOT_MESSAGE = ("YouTube tymczasowo blokuje pobieranie z tego komputera (uznał program za bota). "
               "To nie wina linku ani programu. Zwykle samo mija po kilku godzinach. "
               "Linki otwierają się normalnie w przeglądarce, a pobrane już filmy dalej da się odsłuchać i generować. "
               "Program nie będzie ponawiał prób przez 10 minut, żeby nie przedłużać blokady.")


def video_title(url):
    """Tytuł filmu z oEmbed YouTube (jedno szybkie zapytanie, bez yt-dlp). Pusty tekst przy błędzie."""
    import urllib.parse
    import urllib.request
    m = re.search(r"(?:v=|youtu\.be/)([\w-]{11})", url)
    if not m:
        return ""
    api = ("https://www.youtube.com/oembed?format=json&url="
           + urllib.parse.quote(f"https://www.youtube.com/watch?v={m.group(1)}", safe=""))
    try:
        req = urllib.request.Request(api, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            return (json.load(resp).get("title") or "").strip()
    except Exception:
        return ""


def find_ffmpeg():
    """Zwraca ścieżkę do ffmpeg: wbudowanego w program albo z PATH."""
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return shutil.which("ffmpeg")


def parse_time(text):
    """'20', '20,5' albo '1:05' -> sekundy. Puste pole to błąd."""
    text = text.strip().replace(",", ".")
    if not text:
        raise ValueError("brak sekundy startu")
    secs = 0.0
    for part in text.split(":"):
        secs = secs * 60 + float(part)
    return secs


def start_from_url(url):
    """Czas startu z linku (?t=20, &t=20s, &t=1m5s, ?start=20) albo None."""
    m = re.search(r"[?&#](?:t|start)=([0-9hms:.]+)", url)
    if not m:
        return None
    v = m.group(1)
    if re.fullmatch(r"[0-9:.]+", v):
        return v
    m2 = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+(?:\.\d+)?)s)?", v)
    if m2 and any(m2.groups()):
        h, mi, s = (float(g) if g else 0 for g in m2.groups())
        return f"{h * 3600 + mi * 60 + s:g}"
    return None


URL_RE = re.compile(r"https?://[^\s<>)\]]+")


YOUTUBE_RE = re.compile(r"youtube\.com|youtu\.be", re.I)


def find_url(line):
    """Link z linii; gdy jest ich kilka, pierwszy do YouTube."""
    urls = [u.rstrip(".,;") for u in URL_RE.findall(line)]
    return next((u for u in urls if YOUTUBE_RE.search(u)), urls[0] if urls else None)


def parse_youtube_links(text):
    """Wszystkie linki do YouTube z pliku, po jednym na linię, bez powtórzeń."""
    seen = []
    for line in text.splitlines():
        url = find_url(line)
        if url and YOUTUBE_RE.search(url) and url not in seen:
            seen.append(url)
    return seen


def safe_filename(title):
    """Tytuł filmu -> nazwa pliku dozwolona w Windowsie."""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", title or "").strip(" .")
    return name[:150] or "film"


def unique_stem(stem, used):
    """Dodaje (2), (3)..., gdy ta nazwa już padła w tej partii."""
    candidate, n = stem, 2
    while candidate.lower() in used:
        candidate = f"{stem} ({n})"
        n += 1
    used.add(candidate.lower())
    return candidate


def probe_duration(ffmpeg, path):
    """Długość pliku w sekundach (z ffmpeg) albo None."""
    out = subprocess.run([ffmpeg, "-hide_banner", "-i", str(path)], capture_output=True, text=True,
                         creationflags=NO_WINDOW).stderr
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", out)
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3)) if m else None


class _WaveFormat(ctypes.Structure):
    _fields_ = [("wFormatTag", wintypes.WORD), ("nChannels", wintypes.WORD), ("nSamplesPerSec", wintypes.DWORD),
                ("nAvgBytesPerSec", wintypes.DWORD), ("nBlockAlign", wintypes.WORD),
                ("wBitsPerSample", wintypes.WORD), ("cbSize", wintypes.WORD)]


class _WaveHdr(ctypes.Structure):
    _fields_ = [("lpData", ctypes.c_void_p), ("dwBufferLength", wintypes.DWORD),
                ("dwBytesRecorded", wintypes.DWORD), ("dwUser", ctypes.c_size_t), ("dwFlags", wintypes.DWORD),
                ("dwLoops", wintypes.DWORD), ("lpNext", ctypes.c_void_p), ("reserved", ctypes.c_size_t)]


class LivePlayer:
    """Odtwarzacz podglądu z głośnością zmienianą w trakcie grania.

    Własny strumień przez waveOut: dźwięk idzie do karty w kawałkach po 40 ms i każdy kawałek jest skalowany
    aktualną wartością `gain` (0.0-1.0), więc suwak działa od razu, a głośność systemu i innych programów zostaje."""
    CHUNK_MS = 40
    BUFFERS = 4
    WHDR_INQUEUE = 0x10

    def __init__(self):
        self.gain = 1.0
        self._stop = threading.Event()
        self._thread = None
        w = ctypes.WinDLL("winmm")
        vp, hdr_p = ctypes.c_void_p, ctypes.POINTER(_WaveHdr)
        w.waveOutOpen.argtypes = [ctypes.POINTER(vp), wintypes.UINT, ctypes.POINTER(_WaveFormat),
                                  ctypes.c_size_t, ctypes.c_size_t, wintypes.DWORD]
        for name in ("waveOutPrepareHeader", "waveOutUnprepareHeader", "waveOutWrite"):
            getattr(w, name).argtypes = [vp, hdr_p, wintypes.UINT]
        w.waveOutReset.argtypes = w.waveOutClose.argtypes = [vp]
        w.waveOutPause.argtypes = w.waveOutRestart.argtypes = [vp]
        self._winmm = w
        self.paused = False
        self.duration = 0.0
        self._pos = 0  # bajty już wysłane do karty
        self._seek = None  # żądane przesunięcie (bajty)
        self._clip = None  # (dane, kanały, częstotliwość) ostatniego odsłuchu, do ponownego odtworzenia

    @property
    def playing(self):
        return self._thread is not None and self._thread.is_alive()

    @property
    def position(self):
        """Sekunda, którą słychać teraz (pozycja wysłana do karty minus to, co czeka w buforach)."""
        if not self._clip:
            return 0.0
        _, channels, rate = self._clip
        sent = self._pos if self._seek is None else self._seek
        return max(0.0, min(self.duration, sent / (rate * channels * 2) - self.BUFFERS * self.CHUNK_MS / 1000))

    def play(self, wav_path):
        """Zaczyna grać plik WAV (16 bitów). Rzuca RuntimeError, gdy nie da się otworzyć urządzenia."""
        self.stop()
        with wave.open(str(wav_path), "rb") as w:
            channels, rate, width = w.getnchannels(), w.getframerate(), w.getsampwidth()
            data = w.readframes(w.getnframes())
        if width != 2:
            raise RuntimeError("Odsłuch obsługuje tylko dźwięk 16-bitowy.")
        self._clip = (data, channels, rate)
        self.duration = len(data) / (rate * channels * 2)
        self._start(0.0)

    def _start(self, at):
        data, channels, rate = self._clip
        fmt = _WaveFormat(1, channels, rate, rate * channels * 2, channels * 2, 16, 0)
        hwo = ctypes.c_void_p()
        if self._winmm.waveOutOpen(ctypes.byref(hwo), 0xFFFFFFFF, ctypes.byref(fmt), 0, 0, 0):
            raise RuntimeError("Nie udało się otworzyć urządzenia dźwiękowego.")
        self._pos = min(int(at * rate), len(data) // (channels * 2)) * channels * 2
        self._seek = None
        self.paused = False
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, args=(hwo, data, channels, rate, self._stop), daemon=True)
        self._thread.start()

    def seek(self, sec):
        """Przeskok do wskazanej sekundy odsłuchu (gra też po zakończeniu: wtedy startuje od nowa stąd)."""
        if not self._clip:
            return
        _, channels, rate = self._clip
        sec = max(0.0, min(sec, self.duration - 0.05))
        if self.playing:
            self._seek = int(sec * rate) * channels * 2
        else:
            self._start(sec)

    def toggle_pause(self):
        """Wstrzymuje albo wznawia; po zakończeniu odsłuchu gra go od początku."""
        if self.playing:
            self.paused = not self.paused
        elif self._clip:
            self._start(0.0)

    def stop(self):
        self._stop.set()
        t = self._thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=1.0)

    @staticmethod
    def _scale(part, g0, g1):
        """Skaluje próbki od mnożnika g0 do g1 (płynnie w obrębie kawałka, żeby nie trzaskało)."""
        if g0 >= 0.9999 and g1 >= 0.9999:
            return part
        samples = array.array("h")
        samples.frombytes(part[:len(part) // 2 * 2])
        n = max(len(samples), 1)
        step = (g1 - g0) / n
        return array.array("h", [int(s * (g0 + step * i)) for i, s in enumerate(samples)]).tobytes()

    def _run(self, hwo, data, channels, rate, stop):
        w = self._winmm
        chunk = int(rate * self.CHUNK_MS / 1000) * channels * 2
        bufs = []
        try:
            for _ in range(self.BUFFERS):
                buf, hdr = ctypes.create_string_buffer(chunk), _WaveHdr()
                hdr.lpData, hdr.dwBufferLength = ctypes.addressof(buf), chunk
                w.waveOutPrepareHeader(hwo, ctypes.byref(hdr), ctypes.sizeof(hdr))
                bufs.append((buf, hdr))
            prev, was_paused = self.gain, False
            while not stop.is_set():
                if self._seek is not None:
                    w.waveOutReset(hwo)  # wyrzuca to, co czekało w buforach
                    self._pos, self._seek = self._seek, None
                if self.paused != was_paused:
                    (w.waveOutPause if self.paused else w.waveOutRestart)(hwo)
                    was_paused = self.paused
                if was_paused:
                    time.sleep(0.02)
                    continue
                wrote = False
                if self._pos < len(data):
                    for buf, hdr in bufs:
                        if self._pos >= len(data):
                            break
                        if hdr.dwFlags & self.WHDR_INQUEUE:
                            continue
                        part = data[self._pos:self._pos + chunk]
                        self._pos += len(part)
                        g = self.gain
                        scaled = self._scale(part, prev, g)
                        prev = g
                        ctypes.memmove(buf, scaled, len(scaled))
                        hdr.dwBufferLength = len(scaled)
                        w.waveOutWrite(hwo, ctypes.byref(hdr), ctypes.sizeof(hdr))
                        wrote = True
                elif not any(h.dwFlags & self.WHDR_INQUEUE for _, h in bufs):
                    break
                if not wrote:
                    time.sleep(0.005)
        finally:
            w.waveOutReset(hwo)
            for _, hdr in bufs:
                w.waveOutUnprepareHeader(hwo, ctypes.byref(hdr), ctypes.sizeof(hdr))
            w.waveOutClose(hwo)


def make_clip(ffmpeg, src, dst, start, dur, fade_in, fade_out, wav=False):
    fades = []
    if fade_in > 0:
        fades.append(f"afade=t=in:st=0:d={fade_in}")
    if fade_out > 0:
        fades.append(f"afade=t=out:st={max(dur - fade_out, 0)}:d={fade_out}")
    cmd = [ffmpeg, "-y", "-loglevel", "error", "-ss", str(start), "-t", str(dur),
           "-i", str(src), "-vn", "-map_metadata", "-1"]
    if fades:
        cmd += ["-af", ",".join(fades)]
    cmd += ["-ar", "44100", "-ac", "2"]
    if not wav:
        cmd += ["-codec:a", "libmp3lame", "-b:a", "128k"]
    cmd.append(str(dst))
    r = subprocess.run(cmd, capture_output=True, text=True, creationflags=NO_WINDOW)
    if r.returncode:
        raise RuntimeError(r.stderr.strip() or "błąd ffmpeg")


class App(ctk.CTk):
    def __init__(self):
        ctk.set_appearance_mode("dark")
        super().__init__(fg_color=BG)
        self.title("Konwerter MP3")
        self.geometry("1100x720")
        self.minsize(980, 620)
        self.after(300, self.set_icon)
        self.loader = threading.Thread(target=load_ytdlp, daemon=True)
        self.loader.start()
        fams = set(tkfont.families())
        self.f_head = "Bahnschrift SemiBold" if "Bahnschrift SemiBold" in fams else "Segoe UI Semibold"
        self.f_num = "Bahnschrift" if "Bahnschrift" in fams else "Segoe UI"
        self.f_body = "Segoe UI"
        self.ffmpeg = find_ffmpeg()
        self.tmp = Path(tempfile.mkdtemp(prefix="mp3_"))
        self.cache, self.titles, self.dl_locks = {}, {}, {}
        self.busy = self.suggesting = False
        self.q = queue.Queue()
        self.tab = "free"
        self.rows, self.frames = [], {}
        self.dur = tk.StringVar(value="10")
        self.fade_in = tk.StringVar(value="0")
        self.fade_out = tk.StringVar(value="0")
        self.whole = tk.BooleanVar(value=True)
        self.folder = tk.StringVar(value=str(Path.home() / "Desktop" / "mp3"))
        self.volume = tk.DoubleVar(value=40.0)
        self.volume_text = tk.StringVar()
        self.player = LivePlayer()
        self.preview_token, self.preview_loading, self.preview_row = 0, False, None
        self.blocked_until = 0.0
        self._hover = None
        self.volume.trace_add("write", lambda *a: self.on_volume())
        self.on_volume()
        self.status = tk.StringVar(value=HINT)
        self._last_size, self._frozen, self._thaw_job = None, False, None
        self.bind("<Configure>", self.on_window_configure, add="+")

        self.build_header()
        self.build_settings()
        self.content = tk.Frame(self, bg=BG)
        self.content.pack(fill="both", expand=True, padx=24, pady=(16, 0))
        self.build_list()
        self.build_bottom()
        self.load_config()
        if not self.rows:
            self.add_row()
        self.apply_whole()
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.pump()

    # ---------- układ ----------
    def build_header(self):
        f = tk.Frame(self, bg=BG)
        f.pack(fill="x", padx=24, pady=(16, 0))
        brand = tk.Frame(f, bg=BG)
        brand.pack(side="left")
        tk.Label(brand, text="Konwerter MP3", bg=BG, fg=TEXT, font=(self.f_head, 22)).pack(anchor="w")
        tk.Label(brand, text="autor: okmez", bg=BG, fg=MUTED, font=(self.f_body, 9)).pack(anchor="w")
        spec = tk.Frame(f, bg=BG)
        spec.pack(side="right")
        for k, (name, value) in enumerate(SPEC):
            cell = tk.Frame(spec, bg=BG)
            cell.grid(row=0, column=k * 2, padx=(0, 12))
            self.label(cell, name, 8).pack(anchor="w")
            self.label(cell, value, 12, TEXT, self.f_num).pack(anchor="w")
            if k < len(SPEC) - 1:
                tk.Frame(spec, bg=LINE, width=1, height=28).grid(row=0, column=k * 2 + 1, padx=(0, 12))

    def only_number(self, entry):
        entry.configure(validate="key", validatecommand=(self.register(
            lambda v: re.fullmatch(r"[0-9]*[.,]?[0-9]*", v) is not None), "%P"))

    def build_settings(self):
        f = tk.Frame(self, bg=BG)
        f.pack(fill="x", padx=24, pady=(14, 0))
        for txt, var, is_fade in (("Długość (s)", self.dur, False), ("Fade in (s)", self.fade_in, True),
                                  ("Fade out (s)", self.fade_out, True)):
            box = tk.Frame(f, bg=BG)
            box.pack(side="left", padx=(0, 12))
            self.label(box, txt).pack(anchor="w")
            e = self.entry(box, var, 8)
            self.only_number(e)
            if is_fade:  # puste pole fade'a po wyjściu z niego staje się zerem
                e.bind("<FocusOut>", lambda ev, v=var: v.set("0") if not v.get().strip() else None, add="+")
            e.pack(ipady=4, pady=(2, 0))
        box = tk.Frame(f, bg=BG)
        box.pack(side="left", fill="x", expand=True)
        self.label(box, "Folder zapisu").pack(anchor="w")
        row = tk.Frame(box, bg=BG)
        row.pack(fill="x", pady=(2, 0))
        self.flat_button(row, "Wybierz folder", self.pick_folder).pack(side="right", fill="y", padx=(8, 0))
        self.entry(row, self.folder, 30).pack(side="left", fill="x", expand=True, ipady=4)

    def build_list(self):
        wrap = self.frames["free"] = tk.Frame(self.content, bg=BG)
        wrap.pack(fill="both", expand=True)
        bar = tk.Frame(wrap, bg=BG)
        bar.pack(fill="x", pady=(0, 8))
        self.flat_button(bar, "+  Dodaj film", self.add_row).pack(side="left", ipady=4)
        self.plain_check(bar, "Cały film (bez cięcia)", self.whole, self.apply_whole).pack(side="left", padx=(14, 0))
        scroll = ctk.CTkScrollableFrame(wrap, fg_color=BG, corner_radius=0,
                                        scrollbar_button_color=LINE, scrollbar_button_hover_color=MUTED)
        scroll.pack(fill="both", expand=True)
        self.head = tk.Frame(scroll, bg=BG)
        self.head.pack(fill="x")
        self.grid_list(self.head, [self.label(self.head, t, 9, anchor="w") for t in
                                   ("Nr", "Link do YouTube", "Start (s)", "Dł. (s)", "Fade in", "Fade out", "", "")])
        self.list_parent = tk.Frame(scroll, bg=BG)
        self.list_parent.pack(fill="x")

    @staticmethod
    def grid_list(frame, widgets):
        frame.grid_columnconfigure(1, weight=1)
        for col, w in enumerate(widgets):
            fill = col == 1 or isinstance(w, tk.Entry)
            w.grid(row=0, column=col, sticky="ew" if fill else "w", padx=(0 if col == 0 else 6, 0), pady=2)

    def build_bottom(self):
        self.build_transport()
        f = tk.Frame(self, bg=BG)
        f.pack(fill="x", padx=24, pady=(14, 16))
        self.btn_go = self.button(f, "Konwertuj", self.generate, primary=True, width=190)
        self.btn_go.pack(side="left")
        self.button(f, "Wczytaj z pliku", self.load_list, width=140).pack(side="left", padx=(8, 0))
        self.button(f, "Wyczyść listę", self.clear, width=110).pack(side="left", padx=(8, 0))
        vol = tk.Frame(f, bg=BG)
        vol.pack(side="left", padx=(16, 0))
        tk.Label(vol, textvariable=self.volume_text, bg=BG, fg=MUTED, font=(self.f_body, 9)).pack(anchor="w")
        ctk.CTkSlider(vol, from_=0, to=100, number_of_steps=100, variable=self.volume, width=150, height=16,
                      fg_color=FIELD, progress_color=MUTED, button_color=TEXT, button_hover_color=TEXT_HOVER,
                      ).pack(anchor="w", pady=(4, 0))
        self.button(f, "Instrukcja", self.show_help, width=110).pack(side="right", padx=(8, 0))
        status = tk.Label(f, textvariable=self.status, bg=BG, fg=MUTED, font=(self.f_body, 10), anchor="w",
                          justify="left", wraplength=200)
        status.pack(side="left", fill="x", expand=True, padx=(16, 0))
        status.bind("<Configure>", lambda ev: status.configure(wraplength=max(120, ev.width - 4)))

    def show_help(self):
        old = getattr(self, "help_win", None)
        if old is not None and old.winfo_exists():
            old.lift()
            return
        win = self.help_win = self.new_window("Instrukcja")
        win.transient(self)
        win.geometry(f"640x480+{self.winfo_rootx() + 60}+{self.winfo_rooty() + 60}")
        box = tk.Text(win, bg=BG, fg=TEXT, bd=0, highlightthickness=0, wrap="word", padx=22, pady=16,
                      font=(self.f_body, 11), spacing3=4, cursor="arrow")
        box.pack(fill="both", expand=True)
        box.insert("end", HELP)
        box.configure(state="disabled")
        win.bind("<Escape>", lambda ev: win.destroy())

    # ---------- wiersze ----------
    def current_rows(self):
        return self.rows

    def label_of(self, row):
        return f"Film {row['text']}"

    def on_url_change(self, row):
        """Start z linku (&t=75s) trafia do pola Start; po usunięciu linku czyści się reszta wiersza."""
        url = row["url"].get().strip()
        row["note"] = row["title"] = ""
        if not url:
            for key in ("start", "dur", "fin", "fout"):
                row[key].set("")
            row["auto"], row["state"], row["err"] = "", "empty", ""
            self.paint(row)
            return
        if row["state"] in ("empty", "done", "fail"):
            row["state"], row["err"] = "ready", ""
            self.paint(row)
        t = start_from_url(url)
        cur = row["start"].get()
        if t is not None:
            if cur in ("", row["auto"]):
                row["start"].set(t)
                row["auto"] = t
        elif row["auto"] and cur == row["auto"]:
            row["start"].set("")
            row["auto"] = ""

    def add_row(self, url="", start="", dur="", fin="", fout=""):
        if self.busy:
            return None
        frame = tk.Frame(self.list_parent, bg=BG)
        frame.pack(fill="x", pady=1)
        row = self.new_row("free", str(len(self.rows) + 1))
        row["frame"] = frame
        row["badge"] = tk.Label(frame, text=row["text"], width=4, bg=FIELD, fg=MUTED, font=(self.f_num, 10, "bold"))
        row["badge"].bind("<Button-1>", lambda ev, rw=row: self.badge_click(rw))
        e_url = self.entry(frame, row["url"], 10)
        self.attach_title_tip(row["badge"], row)
        self.attach_title_tip(e_url, row)
        row["e_start"], row["e_dur"] = self.entry(frame, row["start"], 7), self.entry(frame, row["dur"], 7)
        remove = tk.Label(frame, text="✕", bg=BG, fg=MUTED, font=(self.f_body, 10), cursor="hand2", width=2)
        remove.bind("<Button-1>", lambda ev, rw=row: self.remove_row(rw))
        remove.bind("<Enter>", lambda ev: remove.configure(fg="#E8695C"))
        remove.bind("<Leave>", lambda ev: remove.configure(fg=MUTED))
        e_fin, e_fout = self.entry(frame, row["fin"], 7), self.entry(frame, row["fout"], 7)
        self.only_number(e_fin)
        self.only_number(e_fout)
        widgets = [row["badge"], e_url, row["e_start"], row["e_dur"], e_fin, e_fout,
                   self.play_button(frame, lambda rw=row: self.preview(rw)), remove]
        self.grid_list(frame, widgets)
        for w in widgets:
            if isinstance(w, tk.Entry):
                w.grid_configure(ipady=4)
        self.rows.append(row)
        frame.update_idletasks()
        for col, w in enumerate(widgets):  # nagłówek ma te same szerokości kolumn co pola
            if col != 1:
                self.head.grid_columnconfigure(col, minsize=w.winfo_reqwidth() + (6 if col else 0))
        for key, value in (("url", url), ("start", start), ("dur", dur), ("fin", fin), ("fout", fout)):
            if value:
                row[key].set(value)
        self.apply_whole()
        if not url:
            e_url.focus_set()
        return row

    def remove_row(self, row):
        if self.busy:
            return
        row["frame"].destroy()
        self.rows.remove(row)
        for k, r in enumerate(self.rows, 1):
            r["text"] = str(k)
            r["badge"].configure(text=str(k))
        if not self.rows:
            self.add_row()

    def apply_whole(self):
        """Tryb „cały film” wyłącza pola start i długość."""
        state = "disabled" if self.whole.get() else "normal"
        for r in self.rows:
            r["e_start"].configure(state=state)
            r["e_dur"].configure(state=state)

    def reset_rows(self):
        for r in list(self.rows):
            r["frame"].destroy()
        self.rows.clear()

    def clear(self):
        if self.busy or not messagebox.askyesno("Wyczyść listę", "Usunąć wszystkie wpisy?"):
            return
        self.reset_rows()
        self.add_row()
        self.status.set(HINT)

    def load_list(self):
        if self.busy:
            return
        path = filedialog.askopenfilename(title="Wybierz plik z linkami",
                                          filetypes=[("Lista linków", "*.txt *.md"), ("Wszystkie pliki", "*.*")])
        if not path:
            return
        raw = Path(path).read_bytes()
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("cp1250", errors="replace")
        links = parse_youtube_links(text)
        if not links:
            messagebox.showwarning("Brak linków", "W tym pliku nie ma żadnych linków do YouTube.")
            return
        if not self.confirm_replace(any(r["url"].get().strip() for r in self.rows)):
            return
        self.reset_rows()
        for url in links:
            self.add_row(url)
        self.status.set(f"Wczytałem {len(links)} linków z pliku {Path(path).name}.")

    def pick_folder(self):
        d = filedialog.askdirectory(initialdir=self.folder.get())
        if d:
            self.folder.set(d)

    # ---------- konwersja ----------
    def row_params(self, row):
        """(start, długość, fade in, fade out). Cały film: długość None. Puste pola biorą wartości z góry."""
        name = self.label_of(row)

        def own(var, label, default):
            if not var.get().strip():
                return default
            return self.number(var, f"{label} ({name})")

        if self.whole.get():
            return (0.0, None, own(row["fin"], "Fade in", self.number(self.fade_in, "Fade in", optional=True)),
                    own(row["fout"], "Fade out", self.number(self.fade_out, "Fade out", optional=True)))
        try:
            start = parse_time(row["start"].get())
        except ValueError:
            raise ValueError(f"{name}: wpisz sekundę startu")
        default_dur, gfi, gfo = self.settings()
        dur = own(row["dur"], "Długość", default_dur)
        fi, fo = own(row["fin"], "Fade in", gfi), own(row["fout"], "Fade out", gfo)
        if dur <= 0 or fi + fo > dur:
            raise ValueError(f"{name}: fade in i fade out razem nie mogą być dłuższe niż utwór")
        return start, dur, fi, fo

    def generate(self):
        if self.busy or not self.check_ready():
            return
        jobs = [r for r in self.rows if r["url"].get().strip()]
        if not jobs:
            messagebox.showwarning("Brak linków", "Wklej przynajmniej jeden link do filmu.")
            return
        try:
            plan = [(r, r["url"].get().strip(), *self.row_params(r)) for r in jobs]
        except ValueError as e:
            messagebox.showwarning("Popraw dane", str(e))
            return
        self.busy = True
        self.btn_go.configure(state="disabled")
        self.stop_audio()
        threading.Thread(target=self.run_all, args=(plan, Path(self.folder.get())), daemon=True).start()

    def run_all(self, plan, out_dir):
        ok, failed, used = 0, [], set()
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
            for n, (row, url, start, dur, fi, fo) in enumerate(plan, 1):
                self.say(f"Utwór {n} z {len(plan)}: pobieram…")
                try:
                    self.set_state(row, "busy")
                    info = self.download(url)
                    stem = unique_stem(safe_filename(info["title"]), used)
                    if dur is None:  # cały film
                        total = info["duration"]
                        if not total or total - start <= 0:
                            raise ValueError("Nie znam długości filmu. Wyłącz „Cały film” i wpisz długość.")
                        dur = total - start
                        if fi + fo > dur:
                            raise ValueError("Fade in i fade out razem są dłuższe niż film.")
                    make_clip(self.ffmpeg, info["path"], out_dir / f"{stem}.mp3", start, dur, fi, fo)
                    self.set_state(row, "done")
                    ok += 1
                except Exception as e:
                    failed.append(self.label_of(row))
                    self.set_state(row, "fail", str(e))
            msg = f"Gotowe: zapisałem {ok} z {len(plan)} w {out_dir}"
            if failed:
                msg += f". Błąd: {', '.join(failed)}. Kliknij czerwony kafelek, żeby zobaczyć powód."
            self.say(msg)
        except Exception as e:
            self.say(f"Błąd: {e}")
        finally:
            self.busy = False
            self.ui(lambda: self.btn_go.configure(state="normal"))

    # ---------- ustawienia ----------
    def load_config(self):
        try:
            data = json.loads(CONFIG.read_text(encoding="utf-8"))
        except Exception:
            return
        for var, key in ((self.dur, "dur"), (self.fade_in, "fade_in"), (self.fade_out, "fade_out"),
                         (self.folder, "folder")):
            if key in data:
                var.set(data[key])
        self.whole.set(bool(data.get("whole", True)))
        self.volume.set(float(data.get("volume", 40)))
        for item in data.get("rows", []):
            if item.get("url"):
                self.add_row(item["url"], item.get("start", ""), item.get("dur", ""), item.get("fin", ""),
                             item.get("fout", ""))

    def on_close(self):
        data = {"rows": [{k: r[k].get() for k in ("url", "start", "dur", "fin", "fout")} for r in self.rows],
                "dur": self.dur.get(), "fade_in": self.fade_in.get(), "fade_out": self.fade_out.get(),
                "whole": self.whole.get(), "volume": self.volume.get(), "folder": self.folder.get()}
        try:
            CONFIG.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass
        self.stop_audio()
        shutil.rmtree(self.tmp, ignore_errors=True)
        self.destroy()

    # ---------- elementy wspólne i odsłuch ----------
    def set_icon(self, win=None):
        try:
            (win or self).iconbitmap(str(resource("icon.ico")))
        except Exception:
            pass

    def new_window(self, title):
        """Dodatkowe okno (instrukcja, pytania) z ikoną programu zamiast domyślnego piórka Tk."""
        win = tk.Toplevel(self, bg=BG)
        win.title(title)
        self.set_icon(win)
        try:  # ciemny pasek tytułu jak w głównym oknie
            win.update_idletasks()
            hwnd = ctypes.windll.user32.GetParent(win.winfo_id())
            ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(ctypes.c_int(1)), 4)
        except Exception:
            pass
        return win

    def on_window_configure(self, event):
        """Podczas przeciągania krawędzi okna lista się nie przelicza (to ją spowalniało), tylko raz po zatrzymaniu."""
        if event.widget is not self:
            return
        size = (event.width, event.height)
        if size == self._last_size:
            return
        first = self._last_size is None
        self._last_size = size
        if first:
            return
        if not self._frozen:
            self.freeze_content()
        if self._thaw_job:
            self.after_cancel(self._thaw_job)
        self._thaw_job = self.after(120, self.thaw_content)

    def freeze_content(self):
        """Ukrywa listę na czas przeciągania: ukryte widgety nic nie kosztują, a ich przerysowanie było głównym kosztem."""
        self.frames[self.tab].pack_forget()
        self._frozen = True

    def thaw_content(self):
        self._thaw_job = None
        if self._frozen:
            self.frames[self.tab].pack(fill="both", expand=True)
            self._frozen = False

    def ui(self, fn):
        """Wątki tła nie dotykają interfejsu: wrzucają zadanie do kolejki, a okno wykonuje je samo."""
        self.q.put(fn)

    def pump(self):
        try:
            while True:
                self.q.get_nowait()()
        except queue.Empty:
            pass
        self.after(80, self.pump)

    def say(self, text):
        self.ui(lambda: self.status.set(text))

    def entry(self, parent, var, width):
        return tk.Entry(parent, textvariable=var, width=width, bg=FIELD, fg=TEXT, insertbackground=TEXT,
                        relief="flat", bd=0, highlightthickness=1, highlightbackground=LINE,
                        highlightcolor=TEXT, font=(self.f_body, 10), disabledbackground=BG,
                        disabledforeground=MUTED)

    def label(self, parent, text, size=9, color=MUTED, font=None, **kw):
        return tk.Label(parent, text=text, bg=BG, fg=color, font=(font or self.f_body, size), **kw)

    def plain_check(self, parent, text, variable, command=None):
        """Pole wyboru bez ramki fokusu (Windows rysuje ją po kliknięciu)."""
        cb = tk.Checkbutton(parent, text=text, variable=variable, command=command, bg=BG, fg=TEXT,
                            selectcolor=FIELD, activebackground=BG, activeforeground=TEXT,
                            font=(self.f_body, 10), bd=0, highlightthickness=0, cursor="hand2", takefocus=0)
        cb.bind("<FocusIn>", lambda ev: cb.winfo_toplevel().focus_set())
        return cb

    def flat_button(self, parent, text, command, **kw):
        b = tk.Button(parent, text=text, command=command, bg=FIELD, fg=TEXT, bd=0, highlightthickness=0, takefocus=0, relief="flat",
                         activebackground=LINE, activeforeground=TEXT, font=(self.f_body, 10),
                         cursor="hand2", padx=12, **kw)
        b.bind("<FocusIn>", lambda ev: self.focus_set())  # bez ramki fokusu po kliknięciu
        return b

    def button(self, parent, text, command, primary=False, width=140):
        if primary:
            return ctk.CTkButton(parent, text=text, command=command, width=width, height=40, corner_radius=10,
                                 fg_color=TEXT, hover_color=TEXT_HOVER, text_color=BG,
                                 font=(self.f_head, 14))
        return ctk.CTkButton(parent, text=text, command=command, width=width, height=40, corner_radius=10,
                             fg_color=FIELD, hover_color=LINE, text_color=TEXT, font=(self.f_body, 12))

    def play_button(self, parent, command):
        b = tk.Button(parent, text="▶", command=command, bg=KEY, fg=TEXT, bd=0, highlightthickness=0, takefocus=0, relief="flat",
                      activebackground=TEXT, activeforeground=BG, font=(self.f_body, 9), width=3,
                      cursor="hand2")
        b.bind("<FocusIn>", lambda ev: self.focus_set())
        b.bind("<Enter>", lambda ev: b.configure(bg=TEXT, fg=BG))
        b.bind("<Leave>", lambda ev: b.configure(bg=KEY, fg=TEXT))
        return b

    def new_row(self, kind, text):
        row = {"kind": kind, "text": text, "url": tk.StringVar(), "start": tk.StringVar(),
               "dur": tk.StringVar(), "fin": tk.StringVar(), "fout": tk.StringVar(),
               "auto": "", "state": "empty", "err": "", "note": "", "title": ""}
        row["url"].trace_add("write", lambda *a, rw=row: self.on_url_change(rw))
        return row

    def build_transport(self):
        """Pasek odsłuchu u góry, jak w Audacity: pauza, graj, stop, początek, końcówka + przewijanie suwakiem."""
        t = tk.Frame(self, bg=BG)
        t.pack(fill="x", padx=24, pady=(12, 0), before=self.content)
        p = self.player
        self.transport_buttons = {
            "pause": self.icon_button(t, "pause", lambda: p.playing and p.toggle_pause(), "Wstrzymaj / wznów"),
            "play": self.icon_button(t, "play", lambda: (not p.playing or p.paused) and p.toggle_pause(),
                                     "Graj (po zakończeniu od początku)"),
            "stop": self.icon_button(t, "stop", self.stop_audio, "Stop"),
            "first": self.icon_button(t, "first", lambda: p.seek(0.0), "Na początek odsłuchu"),
            "last": self.icon_button(t, "last", self.seek_tail, "Końcówka: ostatnie 3 sekundy"),
        }
        for b in self.transport_buttons.values():
            b.pack(side="left", padx=(0, 6))
        self.seek_var = tk.DoubleVar(value=0.0)
        self.seek_bar = ctk.CTkSlider(t, from_=0, to=1, variable=self.seek_var, height=16, fg_color=FIELD,
                                      progress_color=MUTED, button_color=TEXT, button_hover_color=TEXT_HOVER,
                                      command=lambda v: self.show_time(v))
        self.seek_bar.pack(side="left", fill="x", expand=True, padx=(8, 14))
        self.scrubbing = False
        self.seek_bar.bind("<ButtonPress-1>", lambda ev: setattr(self, "scrubbing", True), add="+")
        self.seek_bar.bind("<ButtonRelease-1>", self.finish_scrub, add="+")
        self.time_text = tk.StringVar(value="0,0 / 0,0 s")
        tk.Label(t, textvariable=self.time_text, bg=BG, fg=MUTED, font=(self.f_body, 10), width=13,
                 anchor="e").pack(side="left")
        self.shown_duration = None
        self.tick_transport()

    def icon_button(self, parent, kind, command, tip):
        """Przycisk z ikoną rysowaną w 4-krotnej rozdzielczości i zmniejszaną (gładkie krawędzie), bez ramki fokusu.
        Jasne tło z ciemną ikoną oznacza stan aktywny."""
        from PIL import Image, ImageDraw, ImageTk
        shapes = {"pause": [("r", 16, 10, 21, 24), ("r", 25, 10, 30, 24)],
                  "play": [("p", 18, 9, 18, 25, 31, 17)],
                  "stop": [("r", 16, 10, 30, 24)],
                  "first": [("r", 14, 10, 17, 24), ("p", 31, 9, 31, 25, 19, 17)],
                  "last": [("p", 15, 9, 15, 25, 27, 17), ("r", 29, 10, 32, 24)]}[kind]

        def render(bg, fg):
            k = 4
            img = Image.new("RGB", (46 * k, 34 * k), bg)
            d = ImageDraw.Draw(img)
            for sh in shapes:
                pts = [v * k for v in sh[1:]]
                if sh[0] == "r":
                    d.rectangle((pts[0], pts[1], pts[2] - 1, pts[3] - 1), fill=fg)
                else:
                    d.polygon(pts, fill=fg)
            return ImageTk.PhotoImage(img.resize((46, 34), Image.LANCZOS))

        imgs = {"idle": render(FIELD, TEXT), "hover": render(LINE, TEXT), "active": render(TEXT, BG)}
        c = tk.Label(parent, image=imgs["idle"], bd=0, highlightthickness=0, cursor="hand2", bg=FIELD)
        c.imgs, c.active = imgs, False  # imgs trzyma obrazki przy życiu
        c.paint = lambda hover=False: c.configure(image=imgs["active" if c.active else "hover" if hover else "idle"])
        c.bind("<Button-1>", lambda ev: command())

        def enter(ev):
            c.paint(True)
            c.before = self.status.get()
            self.status.set(tip)

        def leave(ev):
            c.paint()
            if self.status.get() == tip:  # nic nowego nie wpisano w międzyczasie: wraca poprzedni napis (np. grany utwór)
                self.status.set(c.before)
        c.bind("<Enter>", enter)
        c.bind("<Leave>", leave)
        return c

    def show_time(self, pos):
        self.time_text.set(f"{pos:.1f} / {self.player.duration:.1f} s".replace(".", ","))

    def finish_scrub(self, ev=None):
        self.scrubbing = False
        if self.player._clip:
            self.player.seek(self.seek_var.get())

    def seek_tail(self):
        """Skok na ostatnie 3 sekundy, żeby od razu usłyszeć, jak kończy się utwór."""
        if self.player._clip:
            self.player.seek(max(self.player.duration - 3.0, 0.0))

    def tick_transport(self):
        p = self.player
        dur = p.duration if p._clip else 0.0
        if dur != self.shown_duration:
            self.shown_duration = dur
            self.seek_bar.configure(to=max(dur, 0.1), state="normal" if dur else "disabled")
        if not self.scrubbing:
            pos = p.position if p.playing else 0.0
            self.seek_var.set(pos)
            self.show_time(pos)
        row = self.preview_row  # kafelek świeci, gdy gra odsłuch tego wiersza (także po ponownym "Graj" z paska)
        if row is not None and row["url"].get().strip():
            if p.playing and row["state"] != "busy":
                row["state"], row["err"] = "busy", ""
                self.paint(row)
            elif not p.playing and not self.preview_loading and row["state"] == "busy":
                self.paint_ready(row)
        for name, on in (("pause", p.playing and p.paused), ("play", p.playing and not p.paused)):
            b = self.transport_buttons[name]
            if b.active != on:
                b.active = on
                b.paint()
        self.after(100, self.tick_transport)

    def paint(self, row):
        bg, fg = STATES[row["state"]]
        row["badge"].configure(bg=bg, fg=fg, cursor="hand2" if row["state"] == "fail" or row["url"].get().strip() else "")

    def set_state(self, row, state, err=""):
        def apply():
            row["state"], row["err"] = state, err
            self.paint(row)
        self.ui(apply)

    def attach_title_tip(self, widget, row):
        widget.bind("<Enter>", lambda ev: self.hover_enter(row), add="+")
        widget.bind("<Leave>", lambda ev: self.hover_leave(), add="+")

    def hover_enter(self, row):
        self.hover_leave()
        url = row["url"].get().strip()
        m = re.search(r"(?:v=|youtu\.be/)([\w-]{11})", url)
        vid = m.group(1) if m else ""
        title = row["title"] or (self.cache.get(url) or {}).get("title", "") or self.titles.get(vid, "")
        name = self.label_of(row)
        text = row["note"] or (f"{name}: {title}" if title else "")
        fetch = not text and bool(vid)
        if fetch:
            text = f"{name}: pobieram tytuł…"
        if not text:
            return
        self._hover = (self.status.get(), text)
        self.status.set(text)
        if fetch:
            threading.Thread(target=self.fetch_hover_title, args=(name, vid, text), daemon=True).start()

    def fetch_hover_title(self, name, vid, placeholder):
        title = video_title(f"https://www.youtube.com/watch?v={vid}")
        if title:
            self.titles[vid] = title
        text = f"{name}: {title}" if title else f"{name}: nie udało się pobrać tytułu"
        self.ui(lambda: self.hover_update(placeholder, text))

    def hover_update(self, placeholder, text):
        if self._hover is not None and self._hover[1] == placeholder and self.status.get() == placeholder:
            self._hover = (self._hover[0], text)
            self.status.set(text)

    def hover_leave(self):
        """Po zjechaniu kursorem wraca poprzedni napis na dole (np. tytuł granego utworu), o ile nic go nie zmieniło."""
        if self._hover is not None and self.status.get() == self._hover[1]:
            self.status.set(self._hover[0])
        self._hover = None

    def badge_click(self, row):
        """Kliknięcie numeru wiersza: błąd pokazuje powód, w pozostałych stanach odsłuchuje wiersz (jak ▶)."""
        if row["state"] == "fail" and row["err"]:
            self.show_error(row)
        else:
            self.preview(row)

    def show_error(self, row):
        if row["state"] == "fail" and row["err"]:
            messagebox.showinfo(self.label_of(row), row["err"])

    @staticmethod
    def number(var, name, optional=False):
        """Liczba z pola (przecinek lub kropka). Puste pole: 0, jeśli optional, inaczej błąd."""
        raw = var.get().strip().replace(",", ".")
        if not raw:
            if optional:
                return 0.0
            raise ValueError(f"Wpisz liczbę w polu „{name}”.")
        try:
            value = float(raw)
        except ValueError:
            raise ValueError(f"W polu „{name}” wpisz liczbę, np. 1,5.")
        if value < 0:
            raise ValueError(f"Pole „{name}” nie może być ujemne.")
        return value

    def settings(self):
        """(długość, fade in, fade out). Puste pole lub 0 przy fade'ach oznacza brak fade'u."""
        for var in (self.fade_in, self.fade_out):
            if not var.get().strip():
                var.set("0")
        dur = self.number(self.dur, "Długość")
        fi = self.number(self.fade_in, "Fade in", optional=True)
        fo = self.number(self.fade_out, "Fade out", optional=True)
        if dur <= 0:
            raise ValueError("Długość musi być większa od zera.")
        if fi + fo > dur:
            raise ValueError("Fade in i fade out razem nie mogą być dłuższe niż utwór.")
        return dur, fi, fo

    def download(self, url):
        """Pobiera dźwięk i zwraca {'path', 'title', 'duration'} (z pamięci podręcznej przy powtórce)."""
        with self.dl_locks.setdefault(url, threading.Lock()):
            if time.time() < self.blocked_until and url not in self.cache:
                raise RuntimeError(BOT_MESSAGE)
            try:
                return self.download_locked(url)
            except Exception as e:
                if "confirm you" in str(e) and "not a bot" in str(e):
                    self.blocked_until = time.time() + 600
                    raise RuntimeError(BOT_MESSAGE) from None
                raise

    def download_locked(self, url):
        cached = self.cache.get(url)
        if cached and Path(cached["path"]).exists():
            return cached
        opts = {"format": "bestaudio/best", "outtmpl": str(self.tmp / "%(id)s.%(ext)s"),
                "noplaylist": True, "quiet": True, "no_warnings": True, "ffmpeg_location": self.ffmpeg}
        for attempt in range(DOWNLOAD_TRIES):
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=True)
                    try:
                        path = info["requested_downloads"][0]["filepath"]
                    except (KeyError, IndexError):
                        path = ydl.prepare_filename(info)
                break
            except Exception as e:
                # YouTube losowo odrzuca część świeżych linków do pliku (403). Nowa próba dostaje nowy link.
                if "403" not in str(e):
                    raise
                if attempt == DOWNLOAD_TRIES - 1:
                    raise RuntimeError(f"YouTube odmówił pobrania tego filmu {DOWNLOAD_TRIES} razy z rzędu (błąd 403). "
                                       "Spróbuj ponownie za chwilę. Jeśli to się powtarza, potrzebna może być "
                                       "nowsza wersja pobierania z YouTube.") from None
                opts["continuedl"] = False  # od zera: nowy link może prowadzić do innego formatu
                time.sleep(0.4 * attempt)
        result = {"path": path, "title": info.get("title") or "",
                  "duration": info.get("duration") or probe_duration(self.ffmpeg, path)}
        self.cache[url] = result
        return result

    def check_ready(self):
        if yt_dlp is None:
            if self.loader.is_alive():
                messagebox.showinfo("Chwila", "Program jeszcze się ładuje. Spróbuj za sekundę.")
            else:
                messagebox.showerror("Brak yt-dlp", "Zainstaluj go poleceniem: pip install yt-dlp")
            return False
        if not self.ffmpeg:
            messagebox.showerror("Brak ffmpeg", "Program nie znalazł ffmpeg.")
            return False
        return True

    def update_volume_text(self):
        self.volume_text.set(f"Głośność odsłuchu: {int(self.volume.get())}%")

    def on_volume(self):
        """Każda zmiana suwaka od razu dociera do odtwarzacza (też podczas grania)."""
        self.update_volume_text()
        self.player.gain = self.preview_gain()

    def preview_gain(self):
        """Suwak 0-100% -> mnożnik głośności. Kwadrat daje drobniejszą regulację przy niskich wartościach."""
        return (max(0.0, min(100.0, self.volume.get())) / 100.0) ** 2

    def stop_audio(self):
        """Zatrzymuje odsłuch od razu; trwające pobieranie do odsłuchu też przestaje się liczyć."""
        self.preview_token += 1
        self.preview_loading = False
        self.player.stop()
        row = self.preview_row
        if row is not None and row["state"] == "busy":
            self.paint_ready(row)

    def preview(self, row):
        """Odsłuch wiersza. Można klikać kolejne wiersze bez czekania: nowy odsłuch wypiera poprzedni,
        a sąsiednie wiersze pobierają się w tle, więc przeskok do następnego jest prawie natychmiastowy."""
        if row is self.preview_row and self.player.playing:  # ▶ na wierszu, który gra, zatrzymuje go
            self.stop_audio()
            return
        url = row["url"].get().strip()
        if (self.busy and not self.suggesting) or not url or not self.check_ready():
            return
        try:
            default_dur = self.settings()[0]
            start, dur, fi, fo = self.row_params(row)
        except ValueError as e:
            messagebox.showwarning("Popraw dane", str(e))
            return
        whole = dur is None  # cały film: odsłuch gra tylko początek
        self.preview_token += 1
        token = self.preview_token
        old, self.preview_row = self.preview_row, row
        if old is not None and old is not row and old["state"] == "busy":
            self.paint_ready(old)
        self.set_state(row, "busy")
        self.preview_loading = True
        threading.Thread(target=self.run_preview, args=(token, row, self.label_of(row), url, start,
                                                        default_dur if whole else dur, fi, fo, whole),
                         daemon=True).start()
        self.prefetch_neighbours(row)

    def paint_ready(self, row):
        row["state"], row["err"] = "ready", ""
        self.paint(row)

    def prefetch_neighbours(self, row):
        """Pobiera w tle filmy z wiersza przed i po odsłuchiwanym (jeśli mają link i nie ma ich jeszcze w pamięci)."""
        rows = self.current_rows()
        if row not in rows or yt_dlp is None:
            return
        i = rows.index(row)
        urls = [r["url"].get().strip() for r in (rows[i + 1:i + 2] + rows[max(i - 1, 0):i]) if r is not row]
        urls = [u for u in urls if u and u not in self.cache]
        if urls:
            threading.Thread(target=self.run_prefetch, args=(urls,), daemon=True).start()

    def run_prefetch(self, urls):
        for u in urls:
            try:
                self.download(u)
            except Exception:
                pass  # wyjdzie dopiero przy prawdziwym odsłuchu tego wiersza

    def run_preview(self, token, row, name, url, start, dur, fi, fo, whole=False):
        try:
            self.say(f"{name}: pobieram do odsłuchu…")
            info = self.download(url)
            wav = self.tmp / f"preview_{token}.wav"
            make_clip(self.ffmpeg, info["path"], wav, start, dur, fi, fo, wav=True)
            if token != self.preview_token:  # w międzyczasie kliknięto inny wiersz
                return
            self.player.play(wav)
            self.ui(lambda: self.watch_preview(token, row))
            title = info["title"] if len(info["title"]) <= 70 else info["title"][:67] + "…"
            what = f"„{title}”. " if title else ""
            self.say(f"{name}: {what}Gra odsłuch pierwszych {dur:g} s." if whole
                     else f"{name}: {what}Gra odsłuch {dur:g} s od sekundy {start:g}.")
        except Exception as e:
            if token == self.preview_token:
                self.set_state(row, "fail", str(e))
                self.say(f"{name}: błąd. Kliknij czerwony kafelek, żeby zobaczyć powód.")
        finally:
            if token == self.preview_token:
                self.preview_loading = False

    def watch_preview(self, token, row):
        """Kafelek wiersza świeci się (kolor „w trakcie”), dopóki gra jego odsłuch."""
        if token == self.preview_token and self.player.playing:
            self.after(120, self.watch_preview, token, row)
            return
        if token == self.preview_token and row["state"] == "busy":
            self.paint_ready(row)

    def confirm_replace(self, has_data):
        return not has_data or messagebox.askyesno("Wczytaj listę", "Obecna lista zostanie zastąpiona. Kontynuować?")


if __name__ == "__main__":
    App().mainloop()
