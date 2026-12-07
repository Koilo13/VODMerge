#!/usr/bin/env python3
"""
vod_patch.py - Fill the muted parts of a Twitch VOD with audio from the YouTube upload.

The result keeps the Twitch timeline (so Twitch chat stays in sync), but every
muted stretch gets its sound back from the YouTube VOD, even when YouTube has
parts cut out.

Usage:
    python vod_patch.py twitch.mp4 youtube.mkv -o patched.mp4

Requirements: Python 3.9+, numpy, ffmpeg + ffprobe on PATH.
The YouTube file should contain audio AND (low-res is fine) video: video is used
to locate cuts that fall inside muted stretches.
"""
import argparse
import json
import os
import subprocess
import sys
import tempfile

import numpy as np

AN_SR = 8000            # analysis sample rate
HOP = 160               # 20 ms frames
WIN = 256
FPS = AN_SR / HOP       # 50 feature frames per second
NBANDS = 6
CHUNK = int(20 * FPS)   # 20 s matching chunks
OUT_SR = 48000

FFMPEG = "ffmpeg"
FFPROBE = "ffprobe"


def log(*a):
    print(*a, flush=True)


def fmt(t):
    t = max(0.0, t)
    h, r = divmod(int(round(t)), 3600)
    m, s = divmod(r, 60)
    return f"{h}:{m:02d}:{s:02d}"


def af(sr):
    return f"aresample={sr}:async=1:first_pts=0"


def duration(path):
    out = subprocess.run([FFPROBE, "-v", "error", "-show_entries", "format=duration",
                          "-of", "json", path], capture_output=True, text=True, check=True)
    return float(json.loads(out.stdout)["format"]["duration"])


def has_video(path):
    out = subprocess.run([FFPROBE, "-v", "error", "-select_streams", "v",
                          "-show_entries", "stream=index", "-of", "json", path],
                         capture_output=True, text=True)
    try:
        return len(json.loads(out.stdout).get("streams", [])) > 0
    except Exception:
        return False


# ---------------------------------------------------------------- features
def features(path, label):
    """Stream the whole audio track at 8 kHz -> band energies + frame loudness."""
    log(f"[1/5] Analysing audio of {label} ...")
    p = subprocess.Popen([FFMPEG, "-v", "error", "-i", path, "-vn", "-ac", "1", "-af", af(AN_SR),
                          "-f", "s16le", "-"], stdout=subprocess.PIPE)
    win = np.hanning(WIN).astype(np.float32)
    freqs = np.fft.rfftfreq(WIN, 1 / AN_SR)
    edges = np.geomspace(100, 3900, NBANDS + 1)
    band_idx = [(freqs >= edges[i]) & (freqs < edges[i + 1]) for i in range(NBANDS)]
    tail = np.zeros(0, np.float32)
    feats, rms = [], []
    blk = HOP * 30000
    while True:
        raw = p.stdout.read(blk * 2)
        if not raw:
            break
        x = np.frombuffer(raw, np.int16).astype(np.float32) / 32768.0
        buf = np.concatenate([tail, x])
        n = (len(buf) - WIN) // HOP + 1
        if n <= 0:
            tail = buf
            continue
        fr = np.lib.stride_tricks.as_strided(buf, (n, WIN), (buf.strides[0] * HOP, buf.strides[0]))
        spec = np.abs(np.fft.rfft(fr * win, axis=1)) ** 2
        feats.append(np.stack([spec[:, b].sum(1) for b in band_idx], 1).astype(np.float32))
        rms.append(np.sqrt((fr ** 2).mean(1)).astype(np.float32))
        tail = buf[n * HOP:]
    p.wait()
    if not feats:
        sys.exit(f"Could not read audio from {path}")
    E = np.concatenate(feats)
    r = np.concatenate(rms)
    L = np.log(E + 1e-10)
    # high-pass over ~1 s so loudness differences don't matter
    k = int(FPS)
    cs = np.cumsum(np.vstack([np.zeros((1, NBANDS)), L]), 0)
    idx = np.arange(len(L))
    lo = np.clip(idx - k // 2, 0, len(L))
    hi = np.clip(idx + k // 2 + 1, 0, len(L))
    L = L - (cs[hi] - cs[lo]) / (hi - lo)[:, None]
    L = L / (L.std(0) + 1e-6)
    L = np.clip(L, -5, 5).astype(np.float32)
    log(f"      {fmt(len(L) / FPS)} of audio")
    return L, r


def ncc_search(C, T):
    """Normalised cross-correlation of chunk C (n x B) over T (m x B). Returns scores per lag."""
    n, m = len(C), len(T)
    if m < n:
        return np.array([])
    size = 1 << int(np.ceil(np.log2(m + n)))
    num = np.zeros(m - n + 1)
    for b in range(C.shape[1]):
        num += np.fft.irfft(np.fft.rfft(T[:, b], size) * np.conj(np.fft.rfft(C[:, b], size)), size)[:m - n + 1]
    e = np.concatenate([[0.0], np.cumsum((T.astype(np.float64) ** 2).sum(1))])
    den = np.sqrt(np.maximum(e[n:] - e[:-n], 1e-9)) * np.sqrt((C.astype(np.float64) ** 2).sum())
    return num / den


def ncc_at(C, T, lag):
    if lag < 0 or lag + len(C) > len(T):
        return 0.0
    W = T[lag:lag + len(C)].astype(np.float64)
    c = C.astype(np.float64)
    d = np.sqrt((W ** 2).sum() * (c ** 2).sum())
    return float((W * c).sum() / d) if d > 1e-9 else 0.0


def muted_mask(rms, db):
    m = 20 * np.log10(rms + 1e-12) < db
    # keep only runs of >= 3 s
    out = np.zeros_like(m)
    i, n, minrun = 0, len(m), int(3 * FPS)
    while i < n:
        if m[i]:
            j = i
            while j < n and m[j]:
                j += 1
            if j - i >= minrun:
                out[i:j] = True
            i = j
        else:
            i += 1
    return out


def runs(mask):
    res, i, n = [], 0, len(mask)
    while i < n:
        if mask[i]:
            j = i
            while j < n and mask[j]:
                j += 1
            res.append((i, j))
            i = j
        else:
            i += 1
    return res


# ---------------------------------------------------------------- alignment
def align(T, Tm, Y):
    log("[2/5] Matching YouTube to Twitch ...")
    anchors = []          # (y_frame, offset_frames, score)
    o = None
    n_chunks = len(Y) // CHUNK
    for ci in range(n_chunks):
        y = ci * CHUNK
        C = Y[y:y + CHUNK]
        if (C ** 2).mean() < 0.15:          # too quiet / uninformative
            continue
        found = None
        if o is not None:
            p = y + o
            if 0 <= p and p + CHUNK <= len(T) and Tm[p:p + CHUNK].mean() > 0.3:
                continue                     # Twitch is muted here; cannot judge
            lo = max(0, p - 150)
            seg = T[lo:p + CHUNK + 150]
            s = ncc_search(C, seg)
            if len(s) and s.max() >= 0.5:
                found = (lo + int(s.argmax()) - y, float(s.max()))
        if found is None:
            s = ncc_search(C, T)
            if len(s) and s.max() >= 0.6:
                found = (int(s.argmax()) - y, float(s.max()))
        if found:
            if o is not None and abs(found[0] - o) > 2:
                log(f"      jump at YouTube ~{fmt(y / FPS)}: offset {o / FPS:+.1f}s -> {found[0] / FPS:+.1f}s")
            o = found[0]
            anchors.append((y, o, found[1]))
        if ci % 60 == 0:
            log(f"      {fmt(y / FPS)} / {fmt(len(Y) / FPS)}")
    if not anchors:
        sys.exit("Could not match the two videos at all. Are they the same stream?")
    # group into constant-offset segments
    segs = []
    for y, off, sc in anchors:
        if segs and abs(off - segs[-1]["o"]) <= 2:
            segs[-1]["ys"].append(y)
            segs[-1]["offs"].append(off)
        else:
            segs.append({"o": off, "ys": [y], "offs": [off]})
    for s in segs:
        s["o"] = int(np.median(s["offs"]))
        s["first"], s["last"] = min(s["ys"]), max(s["ys"]) + CHUNK
    # drop isolated one-chunk segments that contradict their neighbours (likely false matches)
    clean = []
    for i, s in enumerate(segs):
        if len(s["ys"]) == 1 and 0 < i < len(segs) - 1 and abs(segs[i - 1]["o"] - segs[i + 1]["o"]) <= 2:
            continue
        clean.append(s)
    merged = []
    for s in clean:
        if merged and abs(s["o"] - merged[-1]["o"]) <= 2:
            merged[-1]["last"] = s["last"]
            merged[-1]["ys"] += s["ys"]
        else:
            merged.append(s)
    return merged


def video_frames(path, start, dur, fps=5):
    w, h = 32, 18
    p = subprocess.run([FFMPEG, "-v", "error", "-ss", f"{max(0, start):.3f}", "-i", path, "-t", f"{dur:.3f}",
                        "-an", "-vf", f"fps={fps},scale={w}:{h},format=gray", "-f", "rawvideo", "-"],
                       capture_output=True)
    a = np.frombuffer(p.stdout, np.uint8).astype(np.float32)
    a = a[:len(a) // (w * h) * (w * h)].reshape(-1, w * h)
    a = (a - a.mean(1, keepdims=True)) / (a.std(1, keepdims=True) + 1.0)
    return a


def resolve_cut(T, Tm, Y, A, B, twitch, youtube, yt_video):
    """Find where (in YouTube frames) segment A ends and segment B begins."""
    o1, o2 = A["o"], B["o"]
    lo = max(0, A["last"] - CHUNK // 2)
    hi = min(len(Y), B["first"] + CHUNK // 2)
    if hi <= lo:
        return (lo + hi) // 2, "exact"
    wlen, step = int(2 * FPS), int(0.5 * FPS)
    last1, first2 = lo, hi
    for y in range(lo, hi - wlen, step):
        C = Y[y:y + wlen]
        if (C ** 2).mean() < 0.15:
            continue
        s1 = ncc_at(C, T, y + o1) if Tm[max(0, y + o1):y + o1 + wlen].mean() < 0.3 else 0
        s2 = ncc_at(C, T, y + o2) if Tm[max(0, y + o2):y + o2 + wlen].mean() < 0.3 else 0
        if s1 > 0.5 and s1 > s2 + 0.2:
            last1 = max(last1, y + wlen // 2)
        elif s2 > 0.5 and s2 > s1 + 0.2:
            first2 = min(first2, y + wlen // 2)
    if first2 < last1:
        first2 = last1
    if first2 - last1 <= int(1.5 * FPS):
        return (last1 + first2) // 2, "audio"
    # does the unresolved zone touch muted Twitch audio? if not, it doesn't matter
    z1 = Tm[max(0, last1 + o1):max(0, first2 + o1)]
    z2 = Tm[max(0, last1 + o2):max(0, first2 + o2)]
    if not (z1.any() or z2.any()):
        return (last1 + first2) // 2, "audio"
    if yt_video:
        a, b = last1 / FPS, first2 / FPS
        vy = video_frames(youtube, a, b - a)
        v1 = video_frames(twitch, a + o1 / FPS, b - a)
        v2 = video_frames(twitch, a + o2 / FPS, b - a)
        n = min(len(vy), len(v1), len(v2))
        if n > 2:
            d1 = ((vy[:n] - v1[:n]) ** 2).mean(1)
            d2 = ((vy[:n] - v2[:n]) ** 2).mean(1)
            lab = np.where(d1 + 0.05 < d2, 1, np.where(d2 + 0.05 < d1, -1, 0))
            # change point maximising agreement
            best, bi = -1e9, 0
            pre = np.concatenate([[0], np.cumsum(lab)])
            for i in range(n + 1):
                sc = pre[i] - (pre[n] - pre[i])
                if sc > best:
                    best, bi = sc, i
            if (lab != 0).sum() >= 2:
                return last1 + int(bi / 5 * FPS), "video"
    return (last1 + first2) // 2, "guess"


def refine_offset(twitch, youtube, y_sec, o_sec):
    """Sample-accurate offset using 4 s of raw audio."""
    def rd(path, st, du):
        p = subprocess.run([FFMPEG, "-v", "error", "-ss", f"{max(0, st):.4f}", "-i", path, "-t", f"{du:.4f}",
                            "-vn", "-ac", "1", "-af", af(AN_SR), "-f", "s16le", "-"], capture_output=True)
        return np.frombuffer(p.stdout, np.int16).astype(np.float64)
    pad = 0.06
    if y_sec + o_sec - pad < 0:
        return None
    a = rd(youtube, y_sec, 4.0)
    b = rd(twitch, y_sec + o_sec - pad, 4.0 + 2 * pad)
    if len(a) < AN_SR * 3 or len(b) < len(a) or a.std() < 1:
        return None
    s = ncc_search(a[:, None], b[:, None])
    if not len(s) or s.max() < 0.6:
        return None
    return o_sec - pad + s.argmax() / AN_SR


# ---------------------------------------------------------------- render
def render(twitch, youtube, pieces, gain, out_audio):
    log("[4/5] Building the patched audio track ...")
    rd = subprocess.Popen([FFMPEG, "-v", "error", "-i", twitch, "-vn", "-ac", "2", "-af", af(OUT_SR),
                           "-f", "s16le", "-"], stdout=subprocess.PIPE)
    wr = subprocess.Popen([FFMPEG, "-v", "error", "-y", "-f", "s16le", "-ar", str(OUT_SR), "-ac", "2", "-i", "-",
                           "-c:a", "aac", "-b:a", "192k", out_audio], stdin=subprocess.PIPE)
    pos = 0
    BLK = OUT_SR * 10
    FADE = int(OUT_SR * 0.01)

    def read_tw(n):
        raw = rd.stdout.read(n * 4)
        a = np.frombuffer(raw, np.int16).reshape(-1, 2).astype(np.float32)
        return a

    for ta, tb, off in pieces:
        sa, sb = int(ta * OUT_SR), int(tb * OUT_SR)
        while pos < sa:
            a = read_tw(min(BLK, sa - pos))
            if not len(a):
                break
            wr.stdin.write(a.astype(np.int16).tobytes())
            pos += len(a)
        yt = subprocess.Popen([FFMPEG, "-v", "error", "-ss", f"{ta - off:.5f}", "-i", youtube, "-vn", "-ac", "2",
                               "-af", af(OUT_SR), "-f", "s16le", "-"], stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL)
        done, total = 0, sb - sa
        while done < total:
            n = min(BLK, total - done)
            tw = read_tw(n)
            if not len(tw):
                break
            n = len(tw)
            raw = yt.stdout.read(n * 4)
            y = np.frombuffer(raw, np.int16).reshape(-1, 2).astype(np.float32) * gain
            if len(y) < n:
                y = np.vstack([y, np.zeros((n - len(y), 2), np.float32)])
            if done == 0:                       # fade in
                f = min(FADE, n)
                r = np.linspace(0, 1, f, dtype=np.float32)[:, None]
                y[:f] = tw[:f] * (1 - r) + y[:f] * r
            if done + n >= total:               # fade out
                f = min(FADE, n)
                r = np.linspace(1, 0, f, dtype=np.float32)[:, None]
                y[-f:] = tw[-f:] * (1 - r) + y[-f:] * r
            wr.stdin.write(np.clip(y, -32768, 32767).astype(np.int16).tobytes())
            done += n
            pos += n
        yt.stdout.close()
        yt.kill()
    while True:
        a = read_tw(BLK)
        if not len(a):
            break
        wr.stdin.write(a.astype(np.int16).tobytes())
    wr.stdin.close()
    wr.wait()
    rd.wait()


class _Args:
    pass


def run(twitch, youtube, output, mute_db=-60.0):
    """Library entry point (used by the VODMerge app)."""
    args = _Args()
    args.twitch, args.youtube, args.output, args.mute_db = twitch, youtube, output, mute_db
    _run(args)


def main():
    ap = argparse.ArgumentParser(description="Fill muted parts of a Twitch VOD with YouTube VOD audio.")
    ap.add_argument("twitch", help="Twitch VOD file (video+audio)")
    ap.add_argument("youtube", help="YouTube VOD file (audio + low-res video is ideal)")
    ap.add_argument("-o", "--output", default="patched.mp4")
    ap.add_argument("--mute-db", type=float, default=-60.0, help="silence threshold for 'muted' (dBFS)")
    _run(ap.parse_args())


def _run(args):

    import shutil
    if not shutil.which(FFMPEG) or not shutil.which(FFPROBE):
        sys.exit("ffmpeg was not found. Run setup.bat first (then open a new window).")
    for f in (args.twitch, args.youtube):
        if not os.path.exists(f):
            sys.exit(f"File not found: {f}")

    T, Trms = features(args.twitch, "Twitch VOD")
    Y, Yrms = features(args.youtube, "YouTube VOD")
    n = min(len(T), len(Trms))
    Tm = muted_mask(Trms[:n], args.mute_db)
    log(f"      Twitch muted: {fmt(Tm.sum() / FPS)} in {len(runs(Tm))} stretches")

    segs = align(T, Tm, Y)
    yt_video = has_video(args.youtube)

    log("[3/5] Locating cuts and fine-tuning sync ...")
    bounds = [0]
    for A, B in zip(segs, segs[1:]):
        cut, how = resolve_cut(T, Tm, Y, A, B, args.twitch, args.youtube, yt_video)
        bounds.append(cut)
        if how == "guess":
            log(f"      ! cut near YouTube {fmt(cut / FPS)} is inside muted audio and could not be pinned "
                f"down exactly (a few seconds there may be off)")
    bounds.append(len(Y))

    # sample-accurate offsets
    for s in segs:
        o_sec = s["o"] / FPS
        cands = []
        for y in s["ys"][:: max(1, len(s["ys"]) // 4)][:4]:
            if Tm[y + s["o"]:y + s["o"] + CHUNK].mean() > 0.1:
                continue
            r = refine_offset(args.twitch, args.youtube, y / FPS + 5, o_sec)
            if r is not None:
                cands.append(r)
        s["o_sec"] = float(np.median(cands)) if cands else o_sec

    # loudness match
    ratios = []
    for s in segs:
        for y in s["ys"]:
            t = y + s["o"]
            if t + CHUNK <= len(Trms) and not Tm[t:t + CHUNK].any():
                a = Trms[t:t + CHUNK].mean()
                b = Yrms[y:y + CHUNK].mean()
                if a > 1e-4 and b > 1e-4:
                    ratios.append(a / b)
    gain = float(np.clip(np.median(ratios), 0.25, 4)) if ratios else 1.0

    # report + patch list
    tw_len = len(Trms) / FPS
    log("")
    log("Timeline (Twitch time):")
    covered = []
    for i, s in enumerate(segs):
        ys, ye = bounds[i] / FPS, bounds[i + 1] / FPS
        ta, tb = max(0.0, ys + s["o_sec"]), min(tw_len, ye + s["o_sec"])
        if tb > ta:
            covered.append((ta, tb, s["o_sec"]))
    prev = 0.0
    for ta, tb, _ in covered:
        if ta - prev > 2:
            log(f"   {fmt(prev)} - {fmt(ta)}  Twitch only (cut from YouTube)")
        log(f"   {fmt(ta)} - {fmt(tb)}  on both")
        prev = tb
    if tw_len - prev > 2:
        log(f"   {fmt(prev)} - {fmt(tw_len)}  Twitch only (cut from YouTube)")

    pieces, unfixable = [], 0.0
    for a, b in runs(Tm):
        ma, mb = a / FPS - 0.25, b / FPS + 0.25
        got = 0.0
        for ta, tb, off in covered:
            pa, pb = max(ma, ta), min(mb, tb)
            if pb - pa > 0.05:
                pieces.append((pa, pb, off))
                got += pb - pa
        unfixable += max(0.0, (b - a) / FPS - got)
    pieces.sort()
    log(f"\nPatching {len(pieces)} muted stretches ({fmt(sum(b - a for a, b, _ in pieces))} of audio).")
    if unfixable > 5:
        log(f"Note: {fmt(unfixable)} is muted on Twitch AND missing from YouTube - that stays silent.")

    tmp = os.path.join(os.path.dirname(os.path.abspath(args.output)), "patch_audio_tmp.m4a")
    render(args.twitch, args.youtube, pieces, gain, tmp)

    log("[5/5] Writing the final video ...")
    subprocess.run([FFMPEG, "-v", "error", "-y", "-i", args.twitch, "-i", tmp, "-map", "0:v:0", "-map", "1:a:0",
                    "-c", "copy", args.output], check=True)
    os.remove(tmp)
    log(f"\nDone: {args.output}")


if __name__ == "__main__":
    main()
