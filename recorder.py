"""LiteRec: small Windows screen recorder (FFmpeg video + WASAPI audio)."""
import ctypes, datetime, os, re, shutil, subprocess, sys, threading, time, wave
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
import pyaudiowpatch as pyaudio

BASE = Path(getattr(sys, "_MEIPASS", Path(__file__).parent))
FFMPEG = str(BASE / "ffmpeg.exe") if (BASE / "ffmpeg.exe").exists() else "ffmpeg"
NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
QUALITY = {"High (bigger file)": 20, "Balanced": 23, "Small file": 28}


def run(args):
    return subprocess.run([FFMPEG, "-hide_banner", *args], capture_output=True,
                          text=True, errors="replace", creationflags=NOWIN)


def encoder_args(name, q):
    q = str(q)
    return ["-c:v", name] + {
        "h264_nvenc": ["-preset", "p5", "-rc", "vbr", "-cq", q, "-b:v", "0"],
        "h264_qsv": ["-preset", "medium", "-global_quality", q],
        "h264_amf": ["-rc", "cqp", "-qp_i", q, "-qp_p", q],
        "libx264": ["-preset", "veryfast", "-crf", q],
    }[name]


def find_encoder():
    """Use the GPU encoder if it really works on this PC, else the CPU."""
    for name in ("h264_nvenc", "h264_qsv", "h264_amf"):
        test = run(["-f", "lavfi", "-i", "color=s=640x360:d=0.2", "-pix_fmt",
                    "yuv420p", "-c:v", name, "-f", "null", "-"])
        if test.returncode == 0:
            return name
    return "libx264"


class AudioTrack:
    """Writes one device to WAV, padding gaps so it stays in sync."""
    def __init__(self, pa, device, path):
        self.rate = int(device["defaultSampleRate"])
        self.ch = max(1, int(device["maxInputChannels"]))
        self.path, self.written, self.lock = path, 0, threading.Lock()
        self.wav = wave.open(str(path), "wb")
        self.wav.setnchannels(self.ch)
        self.wav.setsampwidth(2)
        self.wav.setframerate(self.rate)
        self.start = time.perf_counter()
        self.stream = pa.open(format=pyaudio.paInt16, channels=self.ch,
                              rate=self.rate, input=True, frames_per_buffer=1024,
                              input_device_index=device["index"],
                              stream_callback=self._on_audio)

    def _pad(self, frames):
        if frames > 0:
            self.wav.writeframes(bytes(frames * self.ch * 2))
            self.written += frames

    def _on_audio(self, data, count, info, status):
        with self.lock:
            # WASAPI loopback sends nothing while the PC is silent
            gap = int((time.perf_counter() - self.start) * self.rate) - self.written - count
            if gap > self.rate // 10:
                self._pad(gap)
            self.wav.writeframes(data)
            self.written += count
        return (None, pyaudio.paContinue)

    def stop(self):
        end = time.perf_counter()
        try:
            self.stream.stop_stream()
            self.stream.close()
        finally:
            with self.lock:
                self._pad(int((end - self.start) * self.rate) - self.written)
                self.wav.close()


class App:
    def __init__(self, root):
        self.root, self.proc, self.tracks = root, None, []
        self.busy, self.key_down, self.encoder = True, False, "libx264"
        self.pa = pyaudio.PyAudio()
        root.title("LiteRec")
        root.resizable(False, False)
        f = ttk.Frame(root, padding=16)
        f.grid()

        self.mics = {"Off": None}
        default_mic = "Off"
        try:
            api = self.pa.get_host_api_info_by_type(pyaudio.paWASAPI)
            for i in range(self.pa.get_device_count()):
                d = self.pa.get_device_info_by_index(i)
                if d["hostApi"] == api["index"] and d["maxInputChannels"] > 0 \
                        and not d.get("isLoopbackDevice"):
                    self.mics[d["name"]] = d
                    if i == api["defaultInputDevice"]:
                        default_mic = d["name"]
        except OSError:
            pass

        self.mic = tk.StringVar(value=default_mic)
        self.desk = tk.BooleanVar(value=True)
        self.fps = tk.StringVar(value="30")
        self.quality = tk.StringVar(value="Balanced")
        self.folder = tk.StringVar(value=str(Path.home() / "Videos" / "LiteRec"))
        rows = [("Microphone", ttk.Combobox(f, textvariable=self.mic, values=list(self.mics), state="readonly", width=36)),
                ("Desktop audio", ttk.Checkbutton(f, variable=self.desk, text="Record what you hear")),
                ("Frame rate", ttk.Combobox(f, textvariable=self.fps, values=["30", "60"], state="readonly", width=36)),
                ("Quality", ttk.Combobox(f, textvariable=self.quality, values=list(QUALITY), state="readonly", width=36)),
                ("Save to", ttk.Button(f, text="Choose folder", command=self.choose))]
        for r, (label, widget) in enumerate(rows):
            ttk.Label(f, text=label).grid(row=r, column=0, sticky="w", padx=(0, 12), pady=4)
            widget.grid(row=r, column=1, sticky="w", pady=4)
        ttk.Label(f, textvariable=self.folder, wraplength=350).grid(row=5, columnspan=2, sticky="w")
        self.button = ttk.Button(f, text="Start recording", command=self.toggle, state="disabled")
        self.button.grid(row=6, columnspan=2, sticky="ew", pady=10, ipady=8)
        self.status = tk.StringVar(value="Checking your video encoder...")
        ttk.Label(f, textvariable=self.status, wraplength=350).grid(row=7, columnspan=2, sticky="w")
        root.protocol("WM_DELETE_WINDOW", self.close)
        threading.Thread(target=self.detect, daemon=True).start()
        self.poll_hotkey()

    def ui(self, fn, *args):
        self.root.after(0, fn, *args)

    def detect(self):
        try:
            self.encoder = find_encoder()
            self.ui(self.ready, f"Ready ({self.encoder}). Ctrl+Shift+R starts and stops.")
        except OSError as e:
            self.ui(self.status.set, f"FFmpeg could not run: {e}")

    def ready(self, message):
        self.busy = False
        self.status.set(message)
        self.button.config(text="Start recording", state="normal")

    def choose(self):
        path = filedialog.askdirectory()
        if path:
            self.folder.set(path)

    def poll_hotkey(self):
        if os.name == "nt":
            down = all(ctypes.windll.user32.GetAsyncKeyState(k) & 0x8000 for k in (0x11, 0x10, 0x52))
            if down and not self.key_down:
                self.toggle()
            self.key_down = down
        self.root.after(50, self.poll_hotkey)

    def toggle(self):
        if self.busy:
            return
        self.busy = True
        self.button.config(state="disabled")
        try:
            self.stop() if self.proc else self.start()
        except Exception as e:
            self.stop_audio()
            self.ready("Recording failed.")
            messagebox.showerror("LiteRec", str(e))

    def start(self):
        stamp = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        self.out = Path(self.folder.get()) / f"{stamp}.mp4"
        self.tmp = self.out.parent / f".temp_{stamp}"
        self.tmp.mkdir(parents=True, exist_ok=True)
        if self.desk.get():
            device = self.pa.get_default_wasapi_loopback()
            self.tracks.append(AudioTrack(self.pa, device, self.tmp / "desktop.wav"))
        if self.mics[self.mic.get()]:
            self.tracks.append(AudioTrack(self.pa, self.mics[self.mic.get()], self.tmp / "mic.wav"))
        fps = int(self.fps.get())
        args = (fps, QUALITY[self.quality.get()])
        self.status.set("Starting...")
        threading.Thread(target=self.launch, args=args, daemon=True).start()

    def launch(self, fps, q):
        """Try the fast Desktop Duplication capture, then fall back to GDI."""
        sources = [["-f", "lavfi", "-i", f"ddagrab=framerate={fps},hwdownload,format=bgra"],
                   ["-f", "gdigrab", "-framerate", str(fps), "-i", "desktop"]]
        for source in sources:
            with open(self.tmp / "ffmpeg.log", "w") as log:
                proc = subprocess.Popen(
                    [FFMPEG, "-y", "-hide_banner", "-loglevel", "warning", *source,
                     "-vf", "crop=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p",
                     *encoder_args(self.encoder, q), "-g", str(fps * 2),
                     "-fps_mode", "cfr", str(self.tmp / "video.mkv")],
                    stdin=subprocess.PIPE, stderr=log, creationflags=NOWIN)
            time.sleep(1.5)
            if proc.poll() is None:
                return self.ui(self.recording, proc)
        self.ui(self.failed, f"Screen capture failed. See {self.tmp / 'ffmpeg.log'}")

    def recording(self, proc):
        self.proc, self.busy, self.began = proc, False, time.time()
        self.button.config(text="Stop recording", state="normal")
        self.tick()

    def tick(self):
        if self.proc and not self.busy:
            if self.proc.poll() is not None:
                self.proc = None
                return self.failed(f"Capture stopped unexpectedly. Files are in {self.tmp}")
            m, s = divmod(int(time.time() - self.began), 60)
            self.status.set(f"Recording {m:02}:{s:02}")
            self.root.after(500, self.tick)

    def stop_audio(self):
        for track in self.tracks:
            track.stop()
        self.tracks = []

    def failed(self, message):
        self.stop_audio()
        self.ready(message)
        messagebox.showerror("LiteRec", message)

    def stop(self):
        self.status.set("Saving...")
        proc, self.proc = self.proc, None
        stopped = time.perf_counter()
        try:
            proc.stdin.write(b"q")
            proc.stdin.close()
        except OSError:
            pass
        tracks, self.tracks = self.tracks, []
        for track in tracks:
            track.stop()
        threading.Thread(target=self.export, args=(proc, tracks, stopped), daemon=True).start()

    def export(self, proc, tracks, stopped):
        """Video is copied, not re-encoded, so saving takes seconds."""
        try:
            proc.wait(timeout=60)
            video = str(self.tmp / "video.mkv")
            h, m, s = re.search(r"Duration: (\d+):(\d+):([\d.]+)", run(["-i", video]).stderr).groups()
            length = int(h) * 3600 + int(m) * 60 + float(s)
            args, chains = ["-y", "-i", video], []
            for i, t in enumerate(tracks, 1):
                offset = max(0, stopped - length - t.start)
                args += ["-ss", f"{offset:.3f}", "-i", str(t.path)]
                chains.append(f"[{i}:a]aresample=48000,aformat=channel_layouts=stereo[a{i}]")
            if tracks:
                labels = "".join(f"[a{i}]" for i in range(1, len(tracks) + 1))
                mix = f"amix=inputs={len(tracks)}:duration=longest:normalize=0," if len(tracks) > 1 else ""
                chains.append(f"{labels}{mix}alimiter=limit=0.95:level=false[a]")
                args += ["-filter_complex", ";".join(chains), "-map", "0:v", "-map", "[a]",
                         "-c:a", "aac", "-b:a", "160k"]
            result = run([*args, "-c:v", "copy", "-t", f"{length:.3f}",
                          "-movflags", "+faststart", str(self.out)])
            if result.returncode:
                raise RuntimeError(result.stderr[-600:])
            shutil.rmtree(self.tmp, ignore_errors=True)
            size = self.out.stat().st_size / 1_048_576
            self.ui(self.ready, f"Saved {self.out.name} ({size:.1f} MB)")
        except Exception as e:
            self.ui(self.failed, f"Export failed, raw files kept in {self.tmp}\n{e}")

    def close(self):
        if self.proc or self.busy and self.encoder and self.tracks:
            messagebox.showinfo("LiteRec", "Stop the recording before closing.")
        elif self.status.get() != "Saving...":
            self.pa.terminate()
            self.root.destroy()


if __name__ == "__main__":
    if os.name == "nt":
        ctypes.windll.user32.SetProcessDPIAware()
    window = tk.Tk()
    App(window)
    window.mainloop()
