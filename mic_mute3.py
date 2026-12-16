"""
MicToggle — глобальный мьют/размьют микрофона по любой кнопке (Windows).

Установка:   pip install pynput pycaw comtypes pystray pillow
Запуск:      pythonw mic_toggle.py    (без консоли; живёт в системном трее)
Закрытие окна сворачивает приложение в трей, горячая клавиша работает в фоне.
Полный выход — правый клик по иконке в трее -> «Выход».
"""
import json
import math
import os
import queue
import struct
import sys
import tempfile
import tkinter as tk
import wave
import winreg
import winsound
from array import array
from ctypes import POINTER, cast, windll

from comtypes import CLSCTX_ALL
from PIL import Image, ImageDraw
import pystray
from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume
from pynput import keyboard, mouse

# ---------------------------------------------------------------- конфиг
CONFIG_PATH = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "MicToggle.json")
DEFAULTS = {"hotkey": "f9", "sound": True, "volume": 70, "sound_mode": "tone"}


def load_config():
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            return {**DEFAULTS, **json.load(f)}
    except Exception:
        return dict(DEFAULTS)


def save_config(cfg):
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f)
    except Exception:
        pass


# ---------------------------------------------------------------- звук
RATE = 44100


def tone_samples(freqs, note_len=0.11):
    out = array("h")
    for fr in freqs:
        n = int(RATE * note_len)
        for i in range(n):
            env = min(1, i / (RATE * 0.008)) * min(1, (n - i) / (RATE * 0.05))
            s = math.sin(2 * math.pi * fr * i / RATE) + 0.3 * math.sin(4 * math.pi * fr * i / RATE)
            out.append(int(32767 * 0.9 * env * s / 1.3))
    return RATE, out


def read_wav(path):
    """Читает моно 16-бит WAV, обрезает тишину, нормализует громкость."""
    with wave.open(path, "rb") as w:
        if w.getnchannels() != 1 or w.getsampwidth() != 2:
            return None
        rate = w.getframerate()
        data = array("h")
        data.frombytes(w.readframes(w.getnframes()))
    thr = 600
    idx = [i for i, x in enumerate(data) if abs(x) > thr]
    if not idx:
        return None
    pad = int(rate * 0.03)
    data = data[max(0, idx[0] - pad): idx[-1] + pad]
    peak = max(abs(x) for x in data) or 1
    k = 0.9 * 32767 / peak
    return rate, array("h", (int(x * k) for x in data))


class Sounds:
    """Готовит WAV-файлы «включено/выключено» с учётом режима и громкости."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.base = {}
        self.notice = ""
        tmp = tempfile.gettempdir()
        self.paths = {k: os.path.join(tmp, "MicToggle_%s.wav" % k) for k in ("on", "off")}
        self.rebuild()

    def rebuild(self):
        mode = self.cfg["sound_mode"]
        self.notice = ""
        base = self._tts(mode) if mode != "tone" else None
        if base is None:
            if mode != "tone" and not self.notice:
                self.notice = "Голос недоступен — используется сигнал"
            base = {"on": tone_samples([523, 784, 1047]), "off": tone_samples([784, 523, 392])}
        self.base = base
        self.apply_volume()

    def _tts(self, mode):
        try:
            from comtypes.client import CreateObject
            voice = CreateObject("SAPI.SpVoice")
            if mode == "voice_en":
                lang, texts = 0x09, ("Mic on", "Mic off")
            else:
                lang, texts = 0x19, ("Микрофон включён", "Микрофон выключен")
            chosen = None
            voices = voice.GetVoices()
            for i in range(voices.Count):
                v = voices.Item(i)
                try:
                    lid = int(v.GetAttribute("Language").split(";")[0], 16)
                except Exception:
                    continue
                if lid & 0xFF == lang:
                    chosen = v
                    break
            if chosen is not None:
                voice.Voice = chosen
            else:
                self.notice = "Нужный голос Windows не найден — использован голос по умолчанию"
            out = {}
            for key, text in zip(("on", "off"), texts):
                raw = os.path.join(tempfile.gettempdir(), "MicToggle_raw_%s.wav" % key)
                stream = CreateObject("SAPI.SpFileStream")
                stream.Open(raw, 3, False)
                voice.AudioOutputStream = stream
                voice.Speak(text, 0)
                stream.Close()
                res = read_wav(raw)
                try:
                    os.remove(raw)
                except OSError:
                    pass
                if res is None:
                    return None
                out[key] = res
            return out
        except Exception:
            return None

    def apply_volume(self):
        gain = (self.cfg["volume"] / 100.0) ** 2   # ближе к восприятию громкости
        try:
            winsound.PlaySound(None, winsound.SND_PURGE)
        except Exception:
            pass
        for key, (rate, samples) in self.base.items():
            scaled = array("h", (int(x * gain) for x in samples))
            try:
                with wave.open(self.paths[key], "wb") as w:
                    w.setnchannels(1)
                    w.setsampwidth(2)
                    w.setframerate(rate)
                    w.writeframes(scaled.tobytes())
            except Exception:
                pass

    def play(self, key):
        try:
            winsound.PlaySound(self.paths[key], winsound.SND_FILENAME | winsound.SND_ASYNC)
        except Exception:
            pass


# ---------------------------------------------------------------- микрофон
def _endpoint():
    dev = AudioUtilities.GetMicrophone()
    iface = dev.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
    return cast(iface, POINTER(IAudioEndpointVolume))


def get_muted():
    try:
        return bool(_endpoint().GetMute())
    except Exception:
        return None


def set_muted(value):
    try:
        _endpoint().SetMute(int(value), None)
        return True
    except Exception:
        return False


# ---------------------------------------------------------------- трей / автозапуск
def make_icon(muted):
    col = (255, 77, 94, 255) if muted else (34, 224, 138, 255)
    S = 128
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((4, 4, S - 4, S - 4), fill=(21, 25, 34, 255), outline=col, width=8)
    d.rounded_rectangle((50, 26, 78, 72), radius=14, fill=(238, 241, 247, 255))
    d.arc((38, 44, 90, 90), 0, 180, fill=(238, 241, 247, 255), width=6)
    d.line((64, 90, 64, 102), fill=(238, 241, 247, 255), width=6)
    d.line((50, 102, 78, 102), fill=(238, 241, 247, 255), width=6)
    if muted:
        d.line((30, 28, 98, 100), fill=(21, 25, 34, 255), width=16)
        d.line((30, 28, 98, 100), fill=col, width=8)
    return img


RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def autostart_enabled():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, "MicToggle")
            return True
    except OSError:
        return False


def set_autostart(enable):
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
            if enable:
                exe = sys.executable
                if exe.lower().endswith("python.exe"):
                    exe = exe[:-10] + "pythonw.exe"
                cmd = '"%s" "%s" --hidden' % (exe, os.path.abspath(__file__))
                winreg.SetValueEx(k, "MicToggle", 0, winreg.REG_SZ, cmd)
            else:
                try:
                    winreg.DeleteValue(k, "MicToggle")
                except OSError:
                    pass
    except OSError:
        pass


# ---------------------------------------------------------------- утилиты
BG = "#0b0d12"
CARD = "#151922"
CARD2 = "#1d2230"
BORDER = "#222838"
TEXT = "#eef1f7"
MUTED = "#7d869a"
GREEN = "#22e08a"
RED = "#ff4d5e"


def hex2rgb(c):
    c = c.lstrip("#")
    return tuple(int(c[i:i + 2], 16) for i in (0, 2, 4))


def lerp(c1, c2, t):
    a, b = hex2rgb(c1), hex2rgb(c2)
    return "#%02x%02x%02x" % tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))


def pretty(token):
    if token.startswith("mouse_"):
        names = {"middle": "Колёсико", "x1": "Боковая 1", "x2": "Боковая 2"}
        n = token[6:]
        return "Мышь: " + names.get(n, n)
    if token.startswith("vk"):
        return "Клавиша " + token[2:]
    return token.upper()


def key_token(k):
    if isinstance(k, keyboard.Key):
        return k.name
    if isinstance(k, keyboard.KeyCode):
        if k.char and k.char.isprintable():
            return k.char.lower()
        return "vk%s" % k.vk
    return str(k)


def flat_button(parent, text, cmd, bg=CARD, fg=TEXT, hover=BORDER, size=11, padx=18, pady=10):
    b = tk.Label(parent, text=text, bg=bg, fg=fg, font=("Segoe UI Semibold", size),
                 padx=padx, pady=pady, cursor="hand2")
    b.bind("<Button-1>", lambda e: cmd())
    b.bind("<Enter>", lambda e: b.config(bg=hover))
    b.bind("<Leave>", lambda e: b.config(bg=bg))
    return b


class Slider(tk.Canvas):
    """Ползунок 0–100 в стиле приложения."""

    PAD = 12

    def __init__(self, parent, value, on_change, on_release, width=300):
        super().__init__(parent, width=width, height=32, bg=CARD, highlightthickness=0, cursor="hand2")
        self.w = width
        self.value = value
        self.on_change = on_change
        self.on_release = on_release
        self.bind("<Button-1>", self._set)
        self.bind("<B1-Motion>", self._set)
        self.bind("<ButtonRelease-1>", lambda e: self.on_release())
        self.draw()

    def draw(self):
        self.delete("all")
        y = 16
        x0, x1 = self.PAD, self.w - self.PAD
        x = x0 + (x1 - x0) * self.value / 100
        self.create_line(x0, y, x1, y, fill=BORDER, width=6, capstyle="round")
        if self.value > 0:
            self.create_line(x0, y, x, y, fill=GREEN, width=6, capstyle="round")
        self.create_oval(x - 14, y - 14, x + 14, y + 14, fill=lerp(CARD, GREEN, 0.25), outline="")
        self.create_oval(x - 9, y - 9, x + 9, y + 9, fill=TEXT, outline=GREEN, width=2)

    def _set(self, e):
        x0, x1 = self.PAD, self.w - self.PAD
        v = (e.x - x0) / (x1 - x0) * 100
        self.value = int(round(max(0, min(100, v))))
        self.draw()
        self.on_change(self.value)


# ---------------------------------------------------------------- приложение
class App:
    W, H = 380, 560
    H_SET = 760

    MODES = (("tone", "Сигнал"), ("voice_en", "Mic on / off"), ("voice_ru", "Русский"))

    def __init__(self):
        self.cfg = load_config()
        self.events = queue.Queue()
        self.capturing = False
        self.held = set()
        self.blend = 0.0
        self.t = 0.0
        self.error = False
        self.last_tray_state = None

        m = get_muted()
        self.error = m is None
        self.muted = bool(m)
        self.blend = 0.0 if self.muted else 1.0

        self.root = tk.Tk()
        self.root.title("MicToggle")
        self.root.geometry("%dx%d" % (self.W, self.H))
        self.root.configure(bg=BG)
        self.root.resizable(False, False)

        self.sounds = Sounds(self.cfg)

        self.build_main()
        self.build_settings()
        self.build_tray()

        self.kl = keyboard.Listener(on_press=self.on_press, on_release=self.on_release)
        self.ml = mouse.Listener(on_click=self.on_click)
        self.kl.start()
        self.ml.start()

        self.root.protocol("WM_DELETE_WINDOW", self.hide_window)
        if "--hidden" in sys.argv:
            self.root.withdraw()
        self.poll()
        self.sync()
        self.animate()

    # ---------- трей
    def build_tray(self):
        menu = pystray.Menu(
            pystray.MenuItem("Открыть", lambda: self.events.put("__show__"), default=True),
            pystray.MenuItem(lambda item: "Включить микрофон" if self.muted else "Выключить микрофон",
                             lambda: self.events.put("__toggle__")),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Выход", lambda: self.events.put("__quit__")),
        )
        self.tray = pystray.Icon("MicToggle", make_icon(self.muted), "MicToggle", menu)
        self.tray.run_detached()
        self.update_tray()

    def update_tray(self):
        if self.last_tray_state == self.muted:
            return
        self.last_tray_state = self.muted
        try:
            self.tray.icon = make_icon(self.muted)
            self.tray.title = "Микрофон выключен" if self.muted else "Микрофон включён"
            self.tray.update_menu()
        except Exception:
            pass

    def hide_window(self):
        if self.capturing:
            self.stop_capture()
        self.root.withdraw()

    def show_window(self):
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def quit_app(self):
        try:
            self.tray.stop()
        except Exception:
            pass
        self.close()

    # ---------- главный экран
    def build_main(self):
        self.main = tk.Frame(self.root, bg=BG)
        self.main.place(x=0, y=0, relwidth=1, relheight=1)

        top = tk.Frame(self.main, bg=BG)
        top.pack(fill="x", padx=22, pady=(18, 0))
        tk.Label(top, text="MicToggle", bg=BG, fg=TEXT,
                 font=("Segoe UI Semibold", 15)).pack(side="left")
        gear = tk.Label(top, text="⚙", bg=BG, fg=MUTED, font=("Segoe UI Symbol", 20), cursor="hand2")
        gear.pack(side="right")
        gear.bind("<Button-1>", lambda e: self.open_settings())
        gear.bind("<Enter>", lambda e: gear.config(fg=TEXT))
        gear.bind("<Leave>", lambda e: gear.config(fg=MUTED))

        self.canvas = tk.Canvas(self.main, width=self.W, height=340, bg=BG, highlightthickness=0)
        self.canvas.pack(pady=(10, 0))
        self.canvas.bind("<Button-1>", self.on_canvas_click)

        self.status = tk.Label(self.main, text="", bg=BG, font=("Segoe UI Semibold", 20))
        self.status.pack()
        self.sub = tk.Label(self.main, text="", bg=BG, fg=MUTED, font=("Segoe UI", 11))
        self.sub.pack(pady=(6, 0))

        self.chip = tk.Label(self.main, text="", bg=CARD, fg=TEXT, font=("Segoe UI Semibold", 11),
                             padx=16, pady=7, highlightthickness=1, highlightbackground=BORDER)
        self.chip.pack(pady=(18, 0))
        self.refresh_texts()

    def on_canvas_click(self, e):
        dx, dy = e.x - self.W / 2, e.y - 170
        if dx * dx + dy * dy <= 110 * 110:
            self.toggle()

    def refresh_texts(self):
        on = not self.muted
        col = lerp(RED, GREEN, self.blend)
        self.status.config(text="МИКРОФОН ВКЛЮЧЁН" if on else "МИКРОФОН ВЫКЛЮЧЕН", fg=col)
        if self.error:
            self.sub.config(text="Микрофон по умолчанию не найден")
        else:
            self.sub.config(text="Нажмите кнопку ниже или горячую клавишу")
        self.chip.config(text="Горячая клавиша:  " + pretty(self.cfg["hotkey"]))
        self.update_tray()

    # ---------- рисование
    def animate(self):
        self.t += 0.05
        target = 0.0 if self.muted else 1.0
        self.blend += (target - self.blend) * 0.18
        col = lerp(RED, GREEN, self.blend)
        c = self.canvas
        c.delete("all")
        cx, cy, R = self.W / 2, 170, 98

        pulse = (math.sin(self.t * 2) + 1) / 2 * 6 if not self.muted else 0
        for i in range(12, 0, -1):
            r = R + i * 8 + pulse * (i / 12)
            c.create_oval(cx - r, cy - r, cx + r, cy + r, outline="",
                          fill=lerp(BG, col, 0.012 * (13 - i)))
        c.create_oval(cx - R - 4, cy - R - 4, cx + R + 4, cy + R + 4, outline=col, width=3, fill=CARD)
        c.create_oval(cx - R + 8, cy - R + 8, cx + R - 8, cy + R - 8, outline="", fill=lerp(CARD, col, 0.10))

        w = 42
        top, bot = cy - 46, cy + 28
        c.create_oval(cx - w / 2, top, cx + w / 2, top + w, fill=TEXT, outline="")
        c.create_oval(cx - w / 2, bot - w, cx + w / 2, bot, fill=TEXT, outline="")
        c.create_rectangle(cx - w / 2, top + w / 2, cx + w / 2, bot - w / 2, fill=TEXT, outline="")
        c.create_arc(cx - 36, cy - 28, cx + 36, cy + 46, start=180, extent=180,
                     style="arc", outline=TEXT, width=5)
        c.create_line(cx, cy + 46, cx, cy + 62, fill=TEXT, width=5, capstyle="round")
        c.create_line(cx - 18, cy + 62, cx + 18, cy + 62, fill=TEXT, width=5, capstyle="round")

        s = 1 - self.blend
        if s > 0.02:
            x1, y1 = cx - 52, cy - 58
            x2, y2 = cx + 52, cy + 66
            ex, ey = x1 + (x2 - x1) * s, y1 + (y2 - y1) * s
            c.create_line(x1, y1, ex, ey, fill=CARD, width=16, capstyle="round")
            c.create_line(x1, y1, ex, ey, fill=RED, width=7, capstyle="round")

        self.status.config(fg=col)
        self.root.after(30, self.animate)

    # ---------- логика
    def toggle(self):
        new = not self.muted
        if set_muted(new):
            self.error = False
            self.muted = new
            if self.cfg["sound"]:
                self.sounds.play("off" if new else "on")
        else:
            self.error = True
        self.refresh_texts()

    def sync(self):
        """Подхватываем изменения, сделанные вне приложения."""
        m = get_muted()
        if m is not None:
            self.error = False
            if m != self.muted:
                self.muted = m
        else:
            self.error = True
        self.refresh_texts()
        self.root.after(600, self.sync)

    # ---------- глобальные кнопки (потоки pynput -> очередь)
    def on_press(self, key):
        tok = key_token(key)
        if tok in self.held:
            return
        self.held.add(tok)
        self.events.put(tok)

    def on_release(self, key):
        self.held.discard(key_token(key))

    def on_click(self, x, y, button, pressed):
        if pressed and button.name not in ("left", "right"):
            self.events.put("mouse_" + button.name)

    def poll(self):
        try:
            while True:
                tok = self.events.get_nowait()
                if tok == "__show__":
                    self.show_window()
                elif tok == "__toggle__":
                    self.toggle()
                elif tok == "__quit__":
                    self.quit_app()
                    return
                elif self.capturing:
                    if tok == "esc":
                        self.stop_capture()
                    else:
                        self.cfg["hotkey"] = tok
                        save_config(self.cfg)
                        self.stop_capture()
                        self.refresh_texts()
                        self.update_settings()
                elif tok == self.cfg["hotkey"]:
                    self.toggle()
        except queue.Empty:
            pass
        self.root.after(25, self.poll)

    # ---------- настройки
    def card(self, pady=(14, 0)):
        f = tk.Frame(self.sp, bg=CARD, highlightthickness=1, highlightbackground=BORDER)
        f.pack(fill="x", padx=22, pady=pady)
        return f

    def build_settings(self):
        self.sp = tk.Frame(self.root, bg=BG)

        top = tk.Frame(self.sp, bg=BG)
        top.pack(fill="x", padx=22, pady=(18, 0))
        tk.Label(top, text="Настройки", bg=BG, fg=TEXT, font=("Segoe UI Semibold", 15)).pack(side="left")
        close = tk.Label(top, text="✕", bg=BG, fg=MUTED, font=("Segoe UI Symbol", 16), cursor="hand2")
        close.pack(side="right")
        close.bind("<Button-1>", lambda e: self.close_settings())
        close.bind("<Enter>", lambda e: close.config(fg=TEXT))
        close.bind("<Leave>", lambda e: close.config(fg=MUTED))

        # --- кнопка мьюта
        card = self.card(pady=(22, 0))
        tk.Label(card, text="Кнопка мьюта", bg=CARD, fg=MUTED, font=("Segoe UI", 10)).pack(anchor="w", padx=18, pady=(14, 0))
        self.key_lbl = tk.Label(card, text="", bg=CARD, fg=TEXT, font=("Segoe UI Semibold", 22))
        self.key_lbl.pack(anchor="w", padx=18, pady=(2, 10))
        self.assign_btn = flat_button(card, "Назначить кнопку", self.start_capture,
                                      bg=GREEN, fg="#06130c", hover=lerp(GREEN, "#ffffff", 0.2))
        self.assign_btn.pack(anchor="w", padx=18, pady=(0, 14))
        self.hint = tk.Label(self.sp, text="", bg=BG, fg=MUTED, font=("Segoe UI", 9),
                             wraplength=320, justify="left")
        self.hint.pack(anchor="w", padx=24, pady=(6, 0))

        # --- звук
        card2 = self.card(pady=(12, 0))
        row = tk.Frame(card2, bg=CARD)
        row.pack(fill="x", padx=18, pady=(14, 10))
        tk.Label(row, text="Звуковые сигналы", bg=CARD, fg=TEXT, font=("Segoe UI Semibold", 12)).pack(side="left")
        self.snd_btn = tk.Label(row, text="", font=("Segoe UI Semibold", 10), padx=14, pady=4, cursor="hand2")
        self.snd_btn.pack(side="right")
        self.snd_btn.bind("<Button-1>", lambda e: self.toggle_sound())

        tk.Label(card2, text="Озвучка", bg=CARD, fg=MUTED, font=("Segoe UI", 10)).pack(anchor="w", padx=18)
        seg = tk.Frame(card2, bg=CARD)
        seg.pack(fill="x", padx=14, pady=(6, 0))
        self.mode_lbls = {}
        for key, text in self.MODES:
            l = tk.Label(seg, text=text, font=("Segoe UI Semibold", 10), padx=8, pady=8, cursor="hand2")
            l.pack(side="left", expand=True, fill="x", padx=4)
            l.bind("<Button-1>", lambda e, k=key: self.set_mode(k))
            self.mode_lbls[key] = l

        vrow = tk.Frame(card2, bg=CARD)
        vrow.pack(fill="x", padx=18, pady=(16, 0))
        tk.Label(vrow, text="Громкость", bg=CARD, fg=MUTED, font=("Segoe UI", 10)).pack(side="left")
        self.vol_lbl = tk.Label(vrow, text="", bg=CARD, fg=TEXT, font=("Segoe UI Semibold", 11))
        self.vol_lbl.pack(side="right")
        self.slider = Slider(card2, self.cfg["volume"], self.on_volume, self.on_volume_release)
        self.slider.pack(padx=14, pady=(2, 0))

        tests = tk.Frame(card2, bg=CARD)
        tests.pack(fill="x", padx=14, pady=(10, 4))
        for key, text in (("on", "▶  Mic on"), ("off", "▶  Mic off")):
            b = flat_button(tests, text, lambda k=key: self.sounds.play(k), bg=CARD2, hover=BORDER,
                            size=10, pady=8)
            b.pack(side="left", expand=True, fill="x", padx=4)
        self.notice = tk.Label(card2, text="", bg=CARD, fg=RED, font=("Segoe UI", 9),
                               wraplength=300, justify="left")
        self.notice.pack(anchor="w", padx=18, pady=(2, 10))

        # --- автозапуск
        card3 = self.card()
        row3 = tk.Frame(card3, bg=CARD)
        row3.pack(fill="x", padx=18, pady=14)
        tk.Label(row3, text="Запуск с Windows", bg=CARD, fg=TEXT, font=("Segoe UI Semibold", 12)).pack(side="left")
        self.auto_btn = tk.Label(row3, text="", font=("Segoe UI Semibold", 10), padx=14, pady=4, cursor="hand2")
        self.auto_btn.pack(side="right")
        self.auto_btn.bind("<Button-1>", lambda e: self.toggle_autostart())

        tk.Label(self.sp, text="Закрытие окна сворачивает приложение в трей.\n"
                               "Выход — правый клик по иконке в трее. Настройки сохраняются сами.",
                 bg=BG, fg=MUTED, font=("Segoe UI", 9), justify="left").pack(anchor="w", padx=24, pady=(12, 0))
        self.update_settings()

    def update_settings(self):
        self.key_lbl.config(text=pretty(self.cfg["hotkey"]))
        if not self.capturing:
            self.hint.config(text="Подойдёт любая клавиша, колёсико или боковая кнопка мыши.")
        on = self.cfg["sound"]
        self.snd_btn.config(text="ВКЛ" if on else "ВЫКЛ",
                            bg=GREEN if on else BORDER, fg="#06130c" if on else MUTED)
        for key, lbl in self.mode_lbls.items():
            sel = key == self.cfg["sound_mode"]
            lbl.config(bg=GREEN if sel else CARD2, fg="#06130c" if sel else TEXT)
        self.vol_lbl.config(text="%d%%" % self.cfg["volume"])
        self.notice.config(text=self.sounds.notice)
        a = autostart_enabled()
        self.auto_btn.config(text="ВКЛ" if a else "ВЫКЛ",
                             bg=GREEN if a else BORDER, fg="#06130c" if a else MUTED)

    def toggle_sound(self):
        self.cfg["sound"] = not self.cfg["sound"]
        save_config(self.cfg)
        self.update_settings()
        if self.cfg["sound"]:
            self.sounds.play("on")

    def set_mode(self, key):
        if key == self.cfg["sound_mode"]:
            self.sounds.play("on")
            return
        self.cfg["sound_mode"] = key
        save_config(self.cfg)
        self.root.config(cursor="watch")
        self.root.update_idletasks()
        self.sounds.rebuild()
        self.root.config(cursor="")
        self.update_settings()
        self.sounds.play("on")

    def on_volume(self, value):
        self.cfg["volume"] = value
        self.vol_lbl.config(text="%d%%" % value)

    def on_volume_release(self):
        save_config(self.cfg)
        self.sounds.apply_volume()
        self.sounds.play("on")

    def toggle_autostart(self):
        set_autostart(not autostart_enabled())
        self.update_settings()

    def start_capture(self):
        self.capturing = True
        self.held.clear()
        self.key_lbl.config(text="Нажмите кнопку…", fg=GREEN)
        self.assign_btn.config(text="Esc — отмена")
        self.hint.config(text="Ожидаю нажатие любой клавиши или кнопки мыши.")

    def stop_capture(self):
        self.capturing = False
        self.key_lbl.config(fg=TEXT)
        self.assign_btn.config(text="Назначить кнопку")
        self.update_settings()

    def open_settings(self):
        self.update_settings()
        self.root.geometry("%dx%d" % (self.W, self.H_SET))
        self.sp.place(x=0, y=0, relwidth=1, relheight=1)
        self.sp.lift()

    def close_settings(self):
        if self.capturing:
            self.stop_capture()
        self.sp.place_forget()
        self.root.geometry("%dx%d" % (self.W, self.H))

    def close(self):
        try:
            self.kl.stop()
            self.ml.stop()
        finally:
            self.root.destroy()

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    _mutex = windll.kernel32.CreateMutexW(None, False, "MicToggle_single_instance")
    if windll.kernel32.GetLastError() == 183:  # уже запущено
        sys.exit(0)
    App().run()
