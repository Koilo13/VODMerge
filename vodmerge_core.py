"""
VODMerge core: tool management and the processing pipeline (no GUI code here).
"""
import json
import multiprocessing
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
import zipfile

APP = "VODMerge"
VERSION = "1.0"
IS_WIN = os.name == "nt"
DATA = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), APP)
TOOLS = os.path.join(DATA, "tools")
CONF = os.path.join(DATA, "config.json")
EXE = ".exe" if IS_WIN else ""
UA = {"User-Agent": "VODMerge/" + VERSION}

TOOL_NAMES = ["yt-dlp", "ffmpeg", "ffprobe", "deno", "TwitchDownloaderCLI", "mpv"]


# ------------------------------------------------------------------ setup
def patch_subprocess():
    """No console windows for child processes, and no inherited stdin."""
    if getattr(subprocess, "_vodmerge_patched", False):
        return
    base = subprocess.Popen

    class QuietPopen(base):
        def __init__(self, *a, **k):
            if IS_WIN:
                k["creationflags"] = k.get("creationflags", 0) | 0x08000000  # CREATE_NO_WINDOW
            k.setdefault("stdin", subprocess.DEVNULL)
            super().__init__(*a, **k)

    subprocess.Popen = QuietPopen
    subprocess._vodmerge_patched = True


def setup_env():
    os.makedirs(TOOLS, exist_ok=True)
    if TOOLS not in os.environ.get("PATH", ""):
        os.environ["PATH"] = TOOLS + os.pathsep + os.environ.get("PATH", "")
    patch_subprocess()


def tool(name):
    return os.path.join(TOOLS, name + EXE)


def missing_tools():
    return [n for n in TOOL_NAMES if not os.path.exists(tool(n))]


def load_config():
    try:
        with open(CONF, encoding="utf-8") as f:
            c = json.load(f)
    except Exception:
        c = {}
    c.setdefault("library", os.path.join(os.path.expanduser("~"), "Videos", APP))
    return c


def save_config(c):
    os.makedirs(DATA, exist_ok=True)
    with open(CONF, "w", encoding="utf-8") as f:
        json.dump(c, f, indent=2)


# ------------------------------------------------------------------ downloads
def http_get(url, dest, progress=None):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=60) as r:
        total = int(r.headers.get("Content-Length") or 0)
        done = 0
        tmp = dest + ".part"
        with open(tmp, "wb") as f:
            while True:
                b = r.read(1 << 16)
                if not b:
                    break
                f.write(b)
                done += len(b)
                if progress and total:
                    progress(done * 100.0 / total)
    os.replace(tmp, dest)


def gh_asset(repo, pattern):
    req = urllib.request.Request(f"https://api.github.com/repos/{repo}/releases/latest", headers=UA)
    with urllib.request.urlopen(req, timeout=60) as r:
        rel = json.load(r)
    for a in rel.get("assets", []):
        if re.match(pattern, a["name"]):
            return a["browser_download_url"]
    raise RuntimeError(f"Could not find the download for {repo}")


def extract_from_zip(zpath, names, dest):
    """Extract files (by base name) from a zip, ignoring folders inside it."""
    found = set()
    with zipfile.ZipFile(zpath) as z:
        for info in z.infolist():
            base = os.path.basename(info.filename)
            if base in names:
                with z.open(info) as src, open(os.path.join(dest, base), "wb") as dst:
                    shutil.copyfileobj(src, dst)
                found.add(base)
    miss = set(names) - found
    if miss:
        raise RuntimeError("Download was missing: " + ", ".join(sorted(miss)))


def install_tools(log, progress):
    """Download every helper tool into TOOLS (overwrites = also used for updating)."""
    os.makedirs(TOOLS, exist_ok=True)
    tmp = os.path.join(DATA, "download")
    os.makedirs(tmp, exist_ok=True)
    steps = [
        ("yt-dlp (video downloader)", "file", "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp.exe",
         ["yt-dlp.exe"]),
        ("FFmpeg (video toolkit)", "zip",
         "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip",
         ["ffmpeg.exe", "ffprobe.exe"]),
        ("Deno (needed for YouTube)", "zip",
         "https://github.com/denoland/deno/releases/latest/download/deno-x86_64-pc-windows-msvc.zip", ["deno.exe"]),
        ("TwitchDownloader (chat)", "zip",
         ("lay295/TwitchDownloader", r"^TwitchDownloaderCLI-.*-Windows-x64\.zip$"), ["TwitchDownloaderCLI.exe"]),
        ("7-Zip helper", "file", "https://www.7-zip.org/a/7zr.exe", ["7zr.exe"]),
        ("mpv (video player)", "7z",
         ("shinchiro/mpv-winbuild-cmake", r"^mpv-x86_64-\d{8}-git-[0-9a-f]+\.7z$"), ["mpv.exe"]),
    ]
    n = len(steps)
    for i, (label, kind, src, names) in enumerate(steps):
        log(f"Downloading {label} ...")
        url = gh_asset(*src) if isinstance(src, tuple) else src
        prog = lambda p, i=i: progress((i + p / 100.0) / n * 100.0)
        if kind == "file":
            http_get(url, os.path.join(TOOLS, names[0]), prog)
        elif kind == "zip":
            z = os.path.join(tmp, "dl.zip")
            http_get(url, z, prog)
            extract_from_zip(z, names, TOOLS)
            os.remove(z)
        else:
            a = os.path.join(tmp, "dl.7z")
            http_get(url, a, prog)
            subprocess.run([os.path.join(TOOLS, "7zr.exe"), "e", a, "mpv.exe", "-r", f"-o{TOOLS}", "-y"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
            os.remove(a)
    progress(100)
    shutil.rmtree(tmp, ignore_errors=True)
    log("All tools are ready.")


# ------------------------------------------------------------------ library
def list_streams(library):
    out = []
    if not os.path.isdir(library):
        return out
    for name in sorted(os.listdir(library), reverse=True):
        d = os.path.join(library, name)
        p = os.path.join(d, "patched.mp4")
        if os.path.isfile(p):
            size = 0
            for f in os.listdir(d):
                fp = os.path.join(d, f)
                if os.path.isfile(fp):
                    size += os.path.getsize(fp)
            extra = any(os.path.exists(os.path.join(d, f)) for f in ("twitch.mp4", "youtube.mkv"))
            out.append({"name": name, "path": d, "size": size, "cleanable": extra})
    return out


def watch(folder, overlay=False):
    name = os.path.basename(folder)
    filt = "[vid1][vid2]overlay=W-w:0[vo];[aid1]anull[ao]" if overlay else "[vid1][vid2]hstack[vo];[aid1]anull[ao]"
    args = [tool("mpv"), "patched.mp4", f"--force-media-title={name}"]
    if os.path.exists(os.path.join(folder, "chat.mp4")):
        args += ["--external-file=chat.mp4", f"--lavfi-complex={filt}"]
    if overlay:
        args.append("--fullscreen")
    subprocess.Popen(args, cwd=folder, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def free_space(folder):
    """Delete the files only needed for processing."""
    for f in ("twitch.mp4", "youtube.mkv", "chat.json"):
        p = os.path.join(folder, f)
        if os.path.exists(p):
            os.remove(p)


# ------------------------------------------------------------------ pipeline
class Stopped(Exception):
    pass


def kill_tree(pid):
    try:
        if IS_WIN:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            os.kill(pid, 9)
    except Exception:
        pass


def _patch_worker(q, twitch, youtube, out):
    """Runs vod_patch in a separate process so it can be stopped."""
    setup_env()

    class W:
        buf = ""

        def write(self, s):
            self.buf += s
            while "\n" in self.buf:
                line, self.buf = self.buf.split("\n", 1)
                q.put(("log", line))

        def flush(self):
            pass

    sys.stdout = sys.stderr = W()
    try:
        import vod_patch
        vod_patch.run(twitch, youtube, out)
        q.put(("ok", ""))
    except SystemExit as e:
        q.put(("err", str(e.code)))
    except Exception:
        q.put(("err", traceback.format_exc()))


class Job(threading.Thread):
    """Processes one stream. Talks to the GUI only through `emit(kind, *data)`."""

    STEPS = ["Downloading the Twitch VOD", "Downloading the YouTube VOD", "Downloading Twitch chat",
             "Turning chat into a video", "Fixing the muted parts"]

    def __init__(self, twitch_url, youtube_url, library, emit):
        super().__init__(daemon=True)
        self.tw, self.yt, self.library, self.emit = twitch_url.strip(), youtube_url.strip(), library, emit
        self.stop_flag = threading.Event()
        self.proc = None
        self.folder = None

    # -- helpers
    def log(self, s):
        self.emit("log", s)

    def stop(self):
        self.stop_flag.set()
        p = self.proc
        if p is not None:
            kill_tree(p.pid)

    def check(self):
        if self.stop_flag.is_set():
            raise Stopped()

    def run_proc(self, cmd, cwd=None, pct_re=None):
        """Run a tool, stream its output to the log, report % progress. Returns exit code."""
        self.check()
        self.log("> " + " ".join(os.path.basename(c) if i == 0 else c for i, c in enumerate(cmd)))
        p = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.proc = p
        buf = b""
        last_log = 0.0
        rx = re.compile(pct_re) if pct_re else None
        fd = p.stdout.fileno()
        while True:
            chunk = os.read(fd, 4096)
            if not chunk:
                break
            buf += chunk
            parts = re.split(rb"[\r\n]", buf)
            buf = parts.pop()
            for raw in parts:
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                m = rx.search(line) if rx else None
                if m:
                    try:
                        self.emit("progress", min(100.0, float(m.group(1))))
                    except ValueError:
                        pass
                    det = self.describe(line)
                    if det:
                        self.emit("stats", det)
                    if time.time() - last_log > 5:   # don't flood the log with progress lines
                        self.log(line)
                        last_log = time.time()
                else:
                    self.log(line)
        p.wait()
        self.proc = None
        self.check()
        return p.returncode

    _ytdlp_rx = re.compile(r"([\d.]+)%\s+of\s+~?\s*([\d.]+)\s*([KMGT]?i?B)(?:\s+at\s+(\S+))?(?:\s+ETA\s+(\S+))?")

    def describe(self, line):
        """Turn a tool's progress line into stats for the window (like a game launcher)."""
        m = self._ytdlp_rx.search(line)
        if m:
            pct, size, unit, speed, eta = m.groups()
            pct, size = float(pct), float(size)
            st = {"progress": f"{pct:.1f}%",
                  "done": f"{size * pct / 100:.2f} / {size:.2f} {unit.replace('iB', 'B')}"}
            if speed and "Unknown" not in speed:
                st["speed"] = speed.replace("iB/s", "B/s")
            if eta and "Unknown" not in eta:
                st["eta"] = eta
            return st
        if line.startswith("[STATUS]"):
            text = line.split("-", 1)[-1].strip()
            st = {"text": text}
            p = re.search(r"(\d+(?:\.\d+)?)%", text)
            if p:
                st["progress"] = f"{float(p.group(1)):.0f}%"
            e = re.search(r"ETA[:\s]+([\dhms:]+)", text)
            if e:
                st["eta"] = e.group(1)
            s = re.search(r"\[?([\d.]+x)\]?", text)
            if s:
                st["speed"] = s.group(1) + " realtime"
            return st
        return {}

    def capture(self, cmd):
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        return r.stdout.decode("utf-8", "replace").strip()

    def step(self, i):
        self.check()
        self.emit("step", i, self.STEPS[i])
        self.emit("progress", None)

    @staticmethod
    def _rm(path):
        if os.path.exists(path):
            os.remove(path)

    # -- main
    def run(self):
        t0 = time.time()
        try:
            self.process()
            secs = time.time() - t0
            took = f"{int(secs // 3600)}h {int(secs % 3600 // 60):02d}m"
            with open(os.path.join(self.folder, "time.txt"), "w") as f:
                f.write("Total time: " + took + "\n")
            self.emit("done", self.folder, took)
        except Stopped:
            self.emit("stopped", self.folder)
        except Exception as e:
            if self.stop_flag.is_set():
                self.emit("stopped", self.folder)
            else:
                self.emit("error", str(e) or e.__class__.__name__)

    def pick_folder(self):
        self.log("Looking up the stream ...")
        info = self.capture([tool("yt-dlp"), "--skip-download", "--print",
                             "%(id)s %(upload_date>%Y-%m-%d)s", self.tw])
        parts = info.split()
        vid = parts[0] if parts else ""
        if vid.startswith("v") and vid[1:].isdigit():
            vid = vid[1:]
        if not vid.isdigit():
            m = re.search(r"videos/(\d+)", self.tw)
            if not m:
                raise RuntimeError("That doesn't look like a Twitch VOD link (twitch.tv/videos/...).")
            vid = m.group(1)
        date = parts[1] if len(parts) > 1 and parts[1] != "NA" else ""
        os.makedirs(self.library, exist_ok=True)
        base = date or vid
        if os.path.exists(os.path.join(self.library, vid, "twitch.mp4")):
            base = vid                                     # folder from an older version
        name, n = base, 1
        while True:
            d = os.path.join(self.library, name)
            idf = os.path.join(d, "vodid.txt")
            if not os.path.exists(idf):
                break
            with open(idf) as f:
                if f.read().strip() == vid:
                    break
            n += 1
            name = f"{base} ({n})"
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "vodid.txt"), "w") as f:
            f.write(vid + "\n")
        self.folder = d
        self.emit("folder", name)
        return d, vid

    def process(self):
        if not re.search(r"twitch\.tv/", self.tw):
            raise RuntimeError("The first link must be a Twitch VOD link.")
        if not re.search(r"(youtube\.com|youtu\.be)/", self.yt):
            raise RuntimeError("The second link must be a YouTube link.")
        d, vid = self.pick_folder()
        j = lambda f: os.path.join(d, f)
        dl_pct = r"\[download\]\s+([\d.]+)%"

        # 1 Twitch VOD
        self.step(0)
        if not os.path.exists(j("twitch.mp4")):
            self.run_proc([tool("yt-dlp"), "-N", "8", "--newline", "-o", "twitch.mp4", self.tw], d, dl_pct)
            if not os.path.exists(j("twitch.mp4")):
                raise RuntimeError("The Twitch download failed. Check the link, or see the log for details.")

        # 2 YouTube VOD
        self.step(1)
        if not os.path.exists(j("youtube.mkv")):
            base = [tool("yt-dlp"), "--newline", "-f", "bv*[height<=360]+ba", "--merge-output-format", "mkv",
                    "-o", "youtube.mkv"]
            cookies = os.path.join(DATA, "cookies.txt")
            if os.path.exists(cookies):
                self.run_proc(base + ["--cookies", cookies, self.yt], d, dl_pct)
            else:
                self.run_proc(base + [self.yt], d, dl_pct)
                if not os.path.exists(j("youtube.mkv")):
                    self.log("YouTube may need a login (age-restricted). Trying with your Firefox login ...")
                    self.run_proc(base + ["--cookies-from-browser", "firefox", self.yt], d, dl_pct)
            if not os.path.exists(j("youtube.mkv")):
                raise RuntimeError("The YouTube download failed.\n\nIf the video is age-restricted: install Firefox, "
                                   "log in to YouTube there, close Firefox completely, then press Start again.")

        # 3 chat
        self.step(2)
        if not os.path.exists(j("chat.json")):
            self._rm(j("chat_tmp.json"))
            self.run_proc([tool("TwitchDownloaderCLI"), "chatdownload", "--id", self.tw, "-o", "chat_tmp.json",
                           "--collision", "Overwrite"], d, r"(\d+)%")
            if not os.path.exists(j("chat_tmp.json")):
                raise RuntimeError("The chat download failed. If it says 'Invalid VOD', press "
                                   "'Update tools' and try again.")
            os.replace(j("chat_tmp.json"), j("chat.json"))

        # 4 chat render
        self.step(3)
        if not os.path.exists(j("chat.mp4")):
            h = self.capture([tool("ffprobe"), "-v", "error", "-select_streams", "v:0", "-show_entries",
                              "stream=height", "-of", "csv=p=0", j("twitch.mp4")])
            h = h.splitlines()[0].strip() if h else "1080"
            if not h.isdigit():
                h = "1080"
            self._rm(j("chat_tmp.mp4"))
            self.run_proc([tool("TwitchDownloaderCLI"), "chatrender", "-i", "chat.json", "-h", h, "-w", "400",
                           "--framerate", "30", "-o", "chat_tmp.mp4", "--collision", "Overwrite"], d, r"(\d+)%")
            if not os.path.exists(j("chat_tmp.mp4")):
                raise RuntimeError("Turning the chat into a video failed. See the log for details.")
            os.replace(j("chat_tmp.mp4"), j("chat.mp4"))

        # 5 patch audio
        self.step(4)
        if not os.path.exists(j("patched.mp4")):
            self._rm(j("patched_tmp.mp4"))
            q = multiprocessing.Queue()
            pr = multiprocessing.Process(target=_patch_worker,
                                         args=(q, j("twitch.mp4"), j("youtube.mkv"), j("patched_tmp.mp4")))
            pr.start()
            self.proc = pr
            result = None
            stage_rx = re.compile(r"\[(\d)/5\]")
            pos_rx = re.compile(r"(\d+):(\d\d):(\d\d) / (\d+):(\d\d):(\d\d)")
            stage = 1
            while result is None:
                if self.stop_flag.is_set():
                    kill_tree(pr.pid)
                    raise Stopped()
                try:
                    kind, msg = q.get(timeout=0.3)
                except Exception:
                    if self.stop_flag.is_set():
                        raise Stopped()
                    if not pr.is_alive():
                        result = ("err", "The sound-fixing step stopped unexpectedly.")
                    continue
                if kind == "log":
                    self.log(msg)
                    m = stage_rx.search(msg)
                    if m:
                        stage = int(m.group(1))
                        self.emit("progress", (stage - 1) * 20.0)
                        self.emit("stats", {"progress": f"{(stage - 1) * 20}%",
                                            "text": msg.split("]", 1)[-1].strip(" .")})
                    m = pos_rx.search(msg)
                    if m and stage == 2:
                        g = list(map(int, m.groups()))
                        a, b = g[0] * 3600 + g[1] * 60 + g[2], g[3] * 3600 + g[4] * 60 + g[5]
                        if b:
                            self.emit("progress", 20.0 + 20.0 * a / b)
                            self.emit("stats", {"progress": f"{20 + 20 * a / b:.0f}%"})
                else:
                    result = (kind, msg)
            pr.join(5)
            self.proc = None
            if result[0] != "ok" or not os.path.exists(j("patched_tmp.mp4")):
                raise RuntimeError("Fixing the sound failed:\n" + result[1][-800:])
            os.replace(j("patched_tmp.mp4"), j("patched.mp4"))
        self.emit("progress", 100.0)
