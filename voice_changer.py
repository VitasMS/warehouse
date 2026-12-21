"""
Voice Changer — зміна голосу в реальному часі.

Мікрофон -> обробка (висота тону + ефекти) -> вибраний вихід.
Щоб говорити зміненим голосом у Discord/Zoom/Telegram, виберіть як вихід
віртуальний кабель (наприклад, VB-Cable: "CABLE Input"), а в самій програмі
спілкування виберіть "CABLE Output" як мікрофон.
"""

import threading
import tkinter as tk
from tkinter import ttk, messagebox

import numpy as np

try:
    import sounddevice as sd
except Exception as exc:  # noqa: BLE001
    sd = None
    SD_ERROR = exc

SAMPLE_RATE = 44100
BLOCK_SIZE = 1024


class PitchShifter:
    """Зсув висоти тону методом модульованої лінії затримки з двома відводами."""

    def __init__(self, sample_rate=SAMPLE_RATE, window_ms=40):
        self.window = int(sample_rate * window_ms / 1000)
        self.hist_len = self.window + 4
        self.history = np.zeros(self.hist_len, dtype=np.float32)
        self.phase = 0.0

    def process(self, block, ratio):
        n = len(block)
        data = np.concatenate([self.history, block.astype(np.float32)])
        step = (1.0 - ratio) / self.window
        phases = (self.phase + step * np.arange(n)) % 1.0
        out = np.zeros(n, dtype=np.float32)
        base = self.hist_len + np.arange(n)
        for offset in (0.0, 0.5):
            p = (phases + offset) % 1.0
            delay = p * self.window + 1.0
            pos = base - delay
            i0 = np.floor(pos).astype(np.int64)
            frac = (pos - i0).astype(np.float32)
            sample = data[i0] * (1.0 - frac) + data[i0 + 1] * frac
            gain = 0.5 - 0.5 * np.cos(2.0 * np.pi * p)
            out += sample * gain.astype(np.float32)
        self.phase = (self.phase + step * n) % 1.0
        self.history = data[-self.hist_len:]
        return out


class Effects:
    def __init__(self, sample_rate=SAMPLE_RATE):
        self.sr = sample_rate
        self.t = 0
        self.echo_len = int(sample_rate * 0.25)
        self.echo_buf = np.zeros(self.echo_len, dtype=np.float32)
        self.echo_pos = 0

    def robot(self, block, freq=60.0):
        n = len(block)
        t = (self.t + np.arange(n)) / self.sr
        self.t += n
        return block * np.sin(2 * np.pi * freq * t).astype(np.float32)

    def echo(self, block, mix=0.4):
        out = np.empty_like(block)
        for i, s in enumerate(block):
            delayed = self.echo_buf[self.echo_pos]
            out[i] = s + mix * delayed
            self.echo_buf[self.echo_pos] = s + 0.5 * delayed
            self.echo_pos = (self.echo_pos + 1) % self.echo_len
        return out


PRESETS = {
    "Без змін": (0, False, False),
    "Низький (чоловічий)": (-5, False, False),
    "Дуже низький (монстр)": (-9, False, False),
    "Високий (жіночий)": (4, False, False),
    "Дитячий": (8, False, False),
    "Бурундук": (12, False, False),
    "Робот": (0, True, False),
    "Печера (ехо)": (-3, False, True),
}


class VoiceChangerApp:
    def __init__(self, root):
        self.root = root
        root.title("Voice Changer")
        root.geometry("460x420")
        root.resizable(False, False)

        self.stream = None
        self.shifter = PitchShifter()
        self.fx = Effects()
        self.semitones = tk.DoubleVar(value=0)
        self.robot_on = tk.BooleanVar(value=False)
        self.echo_on = tk.BooleanVar(value=False)
        self.volume = tk.DoubleVar(value=1.0)
        self.level = 0.0

        self._build_ui()
        self._load_devices()
        self._update_meter()
        root.protocol("WM_DELETE_WINDOW", self._on_close)

    # ---------- UI ----------
    def _build_ui(self):
        pad = {"padx": 12, "pady": 4}
        ttk.Label(root_ := self.root, text="Мікрофон (вхід):").pack(anchor="w", **pad)
        self.in_combo = ttk.Combobox(root_, state="readonly", width=60)
        self.in_combo.pack(**pad)

        ttk.Label(root_, text="Вихід (навушники або віртуальний кабель):").pack(anchor="w", **pad)
        self.out_combo = ttk.Combobox(root_, state="readonly", width=60)
        self.out_combo.pack(**pad)

        ttk.Label(root_, text="Пресет:").pack(anchor="w", **pad)
        self.preset_combo = ttk.Combobox(root_, state="readonly", values=list(PRESETS), width=30)
        self.preset_combo.current(0)
        self.preset_combo.pack(anchor="w", **pad)
        self.preset_combo.bind("<<ComboboxSelected>>", self._apply_preset)

        self.pitch_label = ttk.Label(root_, text="Висота тону: 0 пів­тонів")
        self.pitch_label.pack(anchor="w", **pad)
        ttk.Scale(root_, from_=-12, to=12, variable=self.semitones,
                  command=self._on_pitch, length=420).pack(**pad)

        row = ttk.Frame(root_)
        row.pack(anchor="w", **pad)
        ttk.Checkbutton(row, text="Робот", variable=self.robot_on).pack(side="left", padx=(0, 12))
        ttk.Checkbutton(row, text="Ехо", variable=self.echo_on).pack(side="left")

        ttk.Label(root_, text="Гучність:").pack(anchor="w", **pad)
        ttk.Scale(root_, from_=0.0, to=2.0, variable=self.volume, length=420).pack(**pad)

        self.meter = ttk.Progressbar(root_, maximum=1.0, length=420)
        self.meter.pack(**pad)

        self.btn = ttk.Button(root_, text="▶ Старт", command=self.toggle)
        self.btn.pack(pady=10)

        ttk.Label(root_, foreground="#a33",
                  text="Використовуйте навушники, інакше буде зворотний зв'язок (свист).").pack()

    def _load_devices(self):
        if sd is None:
            messagebox.showerror("Помилка", f"Не вдалося завантажити sounddevice:\n{SD_ERROR}")
            return
        devices = sd.query_devices()
        self.in_ids, self.out_ids = [], []
        ins, outs = [], []
        for i, d in enumerate(devices):
            label = f"{i}: {d['name']}"
            if d["max_input_channels"] > 0:
                ins.append(label)
                self.in_ids.append(i)
            if d["max_output_channels"] > 0:
                outs.append(label)
                self.out_ids.append(i)
        self.in_combo["values"] = ins
        self.out_combo["values"] = outs
        try:
            self.in_combo.current(self.in_ids.index(sd.default.device[0]))
        except (ValueError, TypeError):
            if ins:
                self.in_combo.current(0)
        try:
            self.out_combo.current(self.out_ids.index(sd.default.device[1]))
        except (ValueError, TypeError):
            if outs:
                self.out_combo.current(0)

    def _apply_preset(self, _event=None):
        semis, robot, echo = PRESETS[self.preset_combo.get()]
        self.semitones.set(semis)
        self.robot_on.set(robot)
        self.echo_on.set(echo)
        self._on_pitch()

    def _on_pitch(self, _value=None):
        self.pitch_label.config(text=f"Висота тону: {self.semitones.get():+.0f} півтонів")

    def _update_meter(self):
        self.meter["value"] = min(self.level, 1.0)
        self.root.after(50, self._update_meter)

    # ---------- Audio ----------
    def _callback(self, indata, outdata, frames, time_info, status):
        mono = indata[:, 0]
        ratio = 2.0 ** (self.semitones.get() / 12.0)
        out = mono if abs(ratio - 1.0) < 1e-3 else self.shifter.process(mono, ratio)
        if self.robot_on.get():
            out = self.fx.robot(out)
        if self.echo_on.get():
            out = self.fx.echo(out)
        out = np.clip(out * self.volume.get(), -1.0, 1.0)
        self.level = float(np.abs(out).max())
        for ch in range(outdata.shape[1]):
            outdata[:, ch] = out

    def toggle(self):
        if self.stream is None:
            self.start()
        else:
            self.stop()

    def start(self):
        if sd is None:
            return
        try:
            in_dev = self.in_ids[self.in_combo.current()]
            out_dev = self.out_ids[self.out_combo.current()]
            out_ch = min(2, sd.query_devices(out_dev)["max_output_channels"])
            self.stream = sd.Stream(
                samplerate=SAMPLE_RATE, blocksize=BLOCK_SIZE,
                device=(in_dev, out_dev), channels=(1, out_ch),
                dtype="float32", callback=self._callback,
            )
            self.stream.start()
            self.btn.config(text="■ Стоп")
        except Exception as exc:  # noqa: BLE001
            self.stream = None
            messagebox.showerror("Помилка аудіо", str(exc))

    def stop(self):
        if self.stream is not None:
            self.stream.stop()
            self.stream.close()
            self.stream = None
        self.level = 0.0
        self.btn.config(text="▶ Старт")

    def _on_close(self):
        self.stop()
        self.root.destroy()


def main():
    root = tk.Tk()
    VoiceChangerApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
