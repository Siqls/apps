#!/usr/bin/env python3
"""
Звуковой сигнал, когда в области двери на камере появляется движение
(кто-то открывает дверь / входит).

Установка:   pip install opencv-python
Запуск:      python door_alert.py
Клавиши:     q или Esc - выход, r - выбрать область двери заново
"""

import argparse
import math
import os
import platform
import struct
import subprocess
import sys
import tempfile
import threading
import time
import wave

import cv2

CHIME_PATH = os.path.join(tempfile.gettempdir(), "door_alert_chime.wav")


def make_chime(path, rate=44100):
    """Создаёт мягкий двухнотный звонок (соль -> до), ~0.7 сек."""
    notes = [(784.0, 0.0), (1046.5, 0.18)]  # (частота Гц, время старта в сек)
    note_len = 0.5
    total = int(rate * (0.18 + note_len + 0.05))
    samples = [0.0] * total

    for freq, start in notes:
        offset = int(start * rate)
        for i in range(int(note_len * rate)):
            t = i / rate
            envelope = min(1.0, t / 0.005) * math.exp(-t * 7)  # плавное затухание
            wave_val = (math.sin(2 * math.pi * freq * t)
                        + 0.3 * math.sin(2 * math.pi * freq * 2 * t))  # лёгкий "колокольчик"
            samples[offset + i] += 0.4 * envelope * wave_val

    with wave.open(path, "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(rate)
        f.writeframes(b"".join(
            struct.pack("<h", int(max(-1.0, min(1.0, s)) * 32767)) for s in samples
        ))


def play_sound():
    """Проигрывает короткий приятный сигнал (Windows, macOS, Linux)."""
    try:
        if not os.path.exists(CHIME_PATH):
            make_chime(CHIME_PATH)

        system = platform.system()
        if system == "Windows":
            import winsound
            winsound.PlaySound(CHIME_PATH, winsound.SND_FILENAME)
        elif system == "Darwin":
            subprocess.run(["afplay", CHIME_PATH], check=True)
        else:
            try:
                subprocess.run(["paplay", CHIME_PATH], check=True)
            except FileNotFoundError:
                subprocess.run(["aplay", "-q", CHIME_PATH], check=True)
    except Exception:
        print("\a", end="", flush=True)  # запасной вариант


def pick_roi(frame):
    """Даёт пользователю выделить мышью область двери."""
    title = "Select DOOR area, then press ENTER"
    x, y, w, h = map(int, cv2.selectROI(title, frame, showCrosshair=False))
    cv2.destroyWindow(title)
    if w < 10 or h < 10:  # ничего не выбрали - следим за всем кадром
        return 0, 0, frame.shape[1], frame.shape[0]
    return x, y, w, h


def main():
    parser = argparse.ArgumentParser(description="Сигнал при движении у двери")
    parser.add_argument("--camera", type=int, default=0, help="номер камеры (по умолчанию 0)")
    parser.add_argument("--threshold", type=float, default=0.04,
                        help="доля изменившихся пикселей в области, при которой срабатывает "
                             "сигнал (0.01-0.3; меньше = чувствительнее)")
    parser.add_argument("--frames", type=int, default=3,
                        help="сколько кадров подряд должно быть движение (защита от помех)")
    parser.add_argument("--cooldown", type=float, default=5.0,
                        help="пауза между сигналами, секунд")
    args = parser.parse_args()

    cap = cv2.VideoCapture(args.camera)
    if not cap.isOpened():
        sys.exit("Не удалось открыть камеру. Попробуйте другой номер: --camera 1")

    # даём камере "прогреться"
    ok, frame = False, None
    for _ in range(15):
        ok, frame = cap.read()
    if not ok:
        sys.exit("Камера не отдаёт изображение.")

    # создаём звук заранее, чтобы первый сигнал не запаздывал
    if not os.path.exists(CHIME_PATH):
        make_chime(CHIME_PATH)

    roi = pick_roi(frame)
    background = None
    streak = 0
    last_alert = 0.0

    print("Слежу за дверью. Для выхода нажмите q в окне с видео.")

    while True:
        ok, frame = cap.read()
        if not ok:
            break

        x, y, w, h = roi
        gray = cv2.cvtColor(frame[y:y + h, x:x + w], cv2.COLOR_BGR2GRAY)
        gray = cv2.GaussianBlur(gray, (21, 21), 0)

        if background is None:
            background = gray.astype("float")
            continue

        diff = cv2.absdiff(gray, cv2.convertScaleAbs(background))
        mask = cv2.threshold(diff, 25, 255, cv2.THRESH_BINARY)[1]
        ratio = cv2.countNonZero(mask) / mask.size
        triggered = ratio > args.threshold

        streak = streak + 1 if triggered else 0

        now = time.time()
        if streak >= args.frames and now - last_alert > args.cooldown:
            last_alert = now
            print(time.strftime("%H:%M:%S"), "- движение у двери!")
            threading.Thread(target=play_sound, daemon=True).start()

        # фон медленно подстраивается под освещение
        cv2.accumulateWeighted(gray, background, 0.005 if triggered else 0.02)

        # превью
        color = (0, 0, 255) if triggered else (0, 255, 0)
        cv2.rectangle(frame, (x, y), (x + w, y + h), color, 2)
        cv2.putText(frame, f"change: {ratio:.1%}  (threshold {args.threshold:.0%})",
                    (10, 25), cv2.FONT_HERSHEY_SIMPLEX, 0.6, color, 2)
        cv2.imshow("Door alert (q - quit, r - reselect area)", frame)

        key = cv2.waitKey(1) & 0xFF
        if key in (ord("q"), 27):
            break
        if key == ord("r"):
            roi = pick_roi(frame)
            background = None
            streak = 0

    cap.release()
    cv2.destroyAllWindows()


if __name__ == "__main__":
    main()
