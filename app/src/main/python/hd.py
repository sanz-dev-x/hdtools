#!/usr/bin/env python3
import argparse
import atexit
import collections
import json
import mimetypes
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlparse

HOME = os.path.expanduser("~")
BASE = os.path.join(HOME, "hd-tools")
UPLOAD_DIR = os.path.join(BASE, "upload")
LOCAL_OUT = os.path.join(BASE, "out")

VIDEO_EXT = {".mp4", ".mkv", ".mov", ".webm", ".avi", ".3gp", ".m4v", ".ts", ".flv", ".mpg", ".mpeg", ".wmv"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff", ".heic", ".heif", ".gif"}
PROGRESS_RE = re.compile(r"^(frame|fps|stream_\d+_\d+_q|bitrate|total_size|out_time\w*|dup_frames|drop_frames|speed|progress)=")

FFMPEG = None
FFPROBE = None
HAS_X264 = False
DOMAIN = "hd.tools.com"
PORT = 8080
OUT_DIR = LOCAL_OUT

LOGS = []
LOG_SEQ = 0
LOG_LOCK = threading.Lock()
JOBS = {}
QUEUE = queue.Queue()


class Cancelled(Exception):
    pass


def log(msg):
    global LOG_SEQ
    line = time.strftime("%H:%M:%S ") + msg
    print(line, flush=True)
    with LOG_LOCK:
        LOGS.append(line)
        LOG_SEQ += 1
        if len(LOGS) > 600:
            del LOGS[:200]


def read_logs(since):
    with LOG_LOCK:
        if since > LOG_SEQ or since < 0:
            since = 0
        offset = LOG_SEQ - len(LOGS)
        start = max(since - offset, 0)
        return LOGS[start:], LOG_SEQ


def ensure_tools():
    global FFMPEG, FFPROBE, HAS_X264
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")) and shutil.which("pkg"):
        log("ffmpeg belum terpasang, memasang lewat pkg")
        try:
            p = subprocess.Popen(["pkg", "install", "-y", "ffmpeg"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            for line in p.stdout:
                line = line.strip()
                if line:
                    log("pkg: " + line[:120])
            p.wait()
        except OSError as e:
            log("pkg gagal: " + str(e))
    FFMPEG = os.environ.get("HD_FFMPEG") or shutil.which("ffmpeg")
    FFPROBE = os.environ.get("HD_FFPROBE") or shutil.which("ffprobe")
    if not FFMPEG or not FFPROBE:
        log("ffmpeg tidak ditemukan. Jalankan: pkg install ffmpeg")
        return False
    out = subprocess.run([FFMPEG, "-hide_banner", "-encoders"], capture_output=True, text=True).stdout
    HAS_X264 = "libx264" in out
    log("ffmpeg siap" + (" (libx264)" if HAS_X264 else " (tanpa libx264, memakai mpeg4)"))
    return True


def pick_out_dir():
    shared = os.path.join(HOME, "storage", "shared")
    cands = []
    if os.path.isdir(shared):
        cands.append(os.path.join(shared, "HD-Tools"))
    if os.path.isdir("/storage/emulated/0") and os.access("/storage/emulated/0", os.W_OK):
        cands.append("/storage/emulated/0/HD-Tools")
    cands.append(LOCAL_OUT)
    for d in cands:
        try:
            os.makedirs(d, exist_ok=True)
            t = os.path.join(d, ".w")
            open(t, "w").close()
            os.remove(t)
            return d
        except OSError:
            continue
    return LOCAL_OUT


def probe(path):
    r = subprocess.run([FFPROBE, "-v", "error", "-print_format", "json", "-show_streams", "-show_format", path], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError("File tidak bisa dibaca")
    data = json.loads(r.stdout or "{}")
    vids = [s for s in data.get("streams", []) if s.get("codec_type") == "video"]
    auds = [s for s in data.get("streams", []) if s.get("codec_type") == "audio"]
    main = [s for s in vids if not (s.get("disposition") or {}).get("attached_pic")]
    v = (main or vids or [None])[0]
    a = auds[0] if auds else None
    dur = 0.0
    try:
        dur = float((data.get("format") or {}).get("duration") or 0)
    except ValueError:
        pass
    return v, a, dur


def parse_rate(s):
    try:
        n, d = str(s).split("/")
        return float(n) / float(d) if float(d) else 0.0
    except (ValueError, ZeroDivisionError):
        try:
            return float(s)
        except (TypeError, ValueError):
            return 0.0


def rotation(v):
    for sd in v.get("side_data_list") or []:
        if "rotation" in sd:
            try:
                return int(float(sd["rotation"])) % 360
            except (TypeError, ValueError):
                pass
    try:
        return int((v.get("tags") or {}).get("rotate", 0)) % 360
    except (TypeError, ValueError):
        return 0


def run_ffmpeg(job, args, duration):
    if job["cancel"]:
        raise Cancelled()
    cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", "-nostats", "-y", "-progress", "pipe:1"] + args
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
    job["proc"] = proc
    log("ffmpeg " + " ".join(args))
    last = 0
    tail = collections.deque(maxlen=10)
    for line in proc.stdout:
        line = line.strip()
        if not line:
            continue
        if line.startswith("progress=") and time.time() - last >= 1:
            last = time.time()
            log("proses %d%%  kecepatan %s" % (job["progress"] * 100, job["speed"] or "-"))
        elif not PROGRESS_RE.match(line) and not line.startswith(("out_time", "speed=")):
            log(line)
        if line.startswith("out_time_us=") or line.startswith("out_time_ms="):
            try:
                t = int(line.split("=", 1)[1]) / 1e6
            except ValueError:
                continue
            if duration > 0:
                job["progress"] = max(job["progress"], min(t / duration, 0.99))
        elif line.startswith("speed="):
            job["speed"] = line[6:].strip()
        elif not PROGRESS_RE.match(line):
            tail.append(line)
    proc.wait()
    job["proc"] = None
    if job["cancel"]:
        raise Cancelled()
    if proc.returncode != 0:
        raise RuntimeError((" | ".join(tail) or "ffmpeg gagal")[-300:])


def measure_loudness(src):
    r = subprocess.run(
        [FFMPEG, "-hide_banner", "-nostats", "-i", src, "-vn", "-map", "0:a:0", "-af",
         "loudnorm=I=-16:TP=-1.5:LRA=11:print_format=json", "-f", "null", "-"],
        capture_output=True, text=True)
    blocks = re.findall(r"\{[^{}]*\}", r.stderr, re.S)
    if not blocks:
        return None
    try:
        d = json.loads(blocks[-1])
        vals = {k: float(d[k]) for k in ("input_i", "input_tp", "input_lra", "input_thresh", "target_offset")}
    except (ValueError, KeyError):
        return None
    if any(x != x or abs(x) == float("inf") for x in vals.values()):
        return None
    return vals


def audio_filter(m):
    f = "loudnorm=I=-16:TP=-1.5:LRA=11"
    if m:
        f += (":measured_I=%s:measured_TP=%s:measured_LRA=%s:measured_thresh=%s:offset=%s:linear=true"
              % (m["input_i"], m["input_tp"], m["input_lra"], m["input_thresh"], m["target_offset"]))
    return f + ",aresample=48000"


SHARP = {"low": 0.6, "medium": 1.0, "high": 1.5}
SHARP_IMG = {"low": 1.0, "medium": 1.5, "high": 2.2}
SHARP_AI = {"low": 0.3, "medium": 0.6, "high": 1.0}
MODEL_PATH = ""


def process_video(job, src, o, out):
    v, a, dur = probe(src)
    if not v:
        raise RuntimeError("Tidak ada stream video")
    w, h = int(v["width"]), int(v["height"])
    if rotation(v) in (90, 270):
        w, h = h, w
    src_fps = parse_rate(v.get("avg_frame_rate")) or parse_rate(v.get("r_frame_rate"))
    vf = []
    if o.get("clean", True):
        vf.append("hqdn3d=2:1.5:3:3")
    target_fps = {"60": 60, "120": 120}.get(str(o.get("fps")), 0)
    if target_fps and (not src_fps or target_fps > src_fps + 1):
        if o.get("fpsmode") == "smooth":
            vf.append("minterpolate=fps=%d:mi_mode=mci:mc_mode=aobmc:me_mode=bidir:vsbmc=1:me=hexbs" % target_fps)
        else:
            vf.append("minterpolate=fps=%d:mi_mode=blend" % target_fps)
    th = {"720": 720, "1080": 1080, "1440": 1440, "2160": 2160}.get(str(o.get("res")), 0)
    if th:
        s = th / min(w, h)
        if abs(s - 1) > 0.01:
            nw = max(2, int(round(w * s / 2)) * 2)
            nh = max(2, int(round(h * s / 2)) * 2)
            vf.append("scale=%d:%d:flags=lanczos" % (nw, nh))
    amt = SHARP.get(o.get("sharp", "medium"))
    if amt:
        vf.append("unsharp=5:5:%s:5:5:0.0" % amt)

    args = []
    meas = None
    do_norm = bool(a) and o.get("audio", True)
    if do_norm:
        job["message"] = "Mengukur audio"
        job["progress"] = 0.01
        log("Mengukur audio, tunggu sebentar")
        meas = measure_loudness(src)
    job["message"] = "Memproses video"
    args += ["-i", src, "-map", "0:v:0"]
    if a:
        args += ["-map", "0:a:0"]
    if vf:
        args += ["-vf", ",".join(vf)]
    for key, flag in (("color_space", "-colorspace"), ("color_primaries", "-color_primaries"), ("color_transfer", "-color_trc")):
        val = v.get(key)
        if val and val != "unknown":
            args += [flag, val]
    preset = {"fast": "veryfast", "balanced": "medium", "quality": "slow"}.get(o.get("speed"), "veryfast")
    if HAS_X264:
        args += ["-c:v", "libx264", "-preset", preset, "-crf", "23", "-pix_fmt", "yuv420p"]
    else:
        args += ["-c:v", "mpeg4", "-q:v", "5", "-pix_fmt", "yuv420p"]
    if a:
        if do_norm:
            args += ["-af", audio_filter(meas)]
        args += ["-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2"]
    args += ["-max_muxing_queue_size", "1024", "-movflags", "+faststart", "-map_metadata", "0", out]
    run_ffmpeg(job, args, dur)


def process_image_ai(job, src, o, out):
    if not os.path.isfile(MODEL_PATH):
        raise RuntimeError("Model AI tidak ditemukan: " + MODEL_PATH)
    try:
        import numpy as np
        import aiup
    except ImportError as e:
        raise RuntimeError("Modul AI gagal dimuat (%s)" % e)
    v, _, _ = probe(src)
    if not v:
        raise RuntimeError("Gambar tidak valid")
    w, h = int(v["width"]), int(v["height"])
    factor = {"1": 1, "2": 2, "4": 4}.get(str(o.get("scale")), 2)
    while factor > 1 and max(w, h) * factor > 8192:
        factor //= 2
    base = src + ".ai"
    dec, raw = base + ".png", base + ".rgb"
    try:
        job["message"] = "Membaca foto"
        run_ffmpeg(job, ["-i", src, "-frames:v", "1", "-update", "1", "-compression_level", "1", dec], 0)
        dv, _, _ = probe(dec)
        w, h = int(dv["width"]), int(dv["height"])
        data = subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-i", dec, "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if data.returncode != 0 or len(data.stdout) != w * h * 3:
            raise RuntimeError("Gagal membaca piksel foto")
        rgb = np.frombuffer(data.stdout, dtype=np.uint8).reshape(h, w, 3)
        del data
        job["message"] = "AI memproses foto"
        log("AI %dx%d -> %dx%d" % (w, h, w * factor, h * factor))

        def prog(p):
            job["progress"] = max(job["progress"], min(p * 0.95, 0.95))

        res = aiup.upscale(rgb, factor, MODEL_PATH, prog, lambda: job["cancel"])
        if res is None:
            raise Cancelled()
        job["message"] = "Menyimpan hasil"
        res.tofile(raw)
        del res, rgb
        args = ["-f", "rawvideo", "-pix_fmt", "rgb24", "-s", "%dx%d" % (w * factor, h * factor), "-i", raw]
        amt = SHARP_AI.get(o.get("sharp", "medium"))
        if amt:
            args += ["-vf", "unsharp=5:5:%s:5:5:0.0" % amt]
        args += ["-frames:v", "1", "-update", "1"]
        if out.endswith(".jpg"):
            args += ["-q:v", "4"]
        else:
            args += ["-compression_level", "9"]
        args += [out]
        run_ffmpeg(job, args, 0)
    finally:
        for f in (dec, raw):
            try:
                os.remove(f)
            except OSError:
                pass


def process_image(job, src, o, out):
    if o.get("ai", False):
        return process_image_ai(job, src, o, out)
    v, _, _ = probe(src)
    if not v:
        raise RuntimeError("Gambar tidak valid")
    w, h = int(v["width"]), int(v["height"])
    factor = {"1": 1.0, "2": 2.0, "4": 4.0}.get(str(o.get("scale")), 2.0)
    if max(w, h) * factor > 8192:
        factor = 8192 / max(w, h)
    vf = []
    if o.get("clean", True):
        vf.append("hqdn3d=1.5:1.5:0:0")
    if abs(factor - 1) > 0.01:
        nw = max(2, int(round(w * factor)))
        nh = max(2, int(round(h * factor)))
        vf.append("scale=%d:%d:flags=lanczos" % (nw, nh))
    amt = SHARP_IMG.get(o.get("sharp", "medium"))
    if amt:
        ms = 5 if factor < 1.99 else (7 if factor < 3.99 else 9)
        vf.append("unsharp=%d:%d:%s:%d:%d:0.0" % (ms, ms, amt, ms, ms))
    job["message"] = "Memproses foto"
    args = ["-i", src]
    if vf:
        args += ["-vf", ",".join(vf)]
    args += ["-frames:v", "1", "-update", "1"]
    if out.endswith(".jpg"):
        args += ["-q:v", "4"]
    else:
        args += ["-compression_level", "9"]
    args += [out]
    run_ffmpeg(job, args, 0)


def safe_stem(name):
    stem = os.path.splitext(os.path.basename(name))[0]
    stem = re.sub(r"[^\w.\- ]+", "_", stem).strip(" ._") or "hasil"
    return stem[:60]


def public(job):
    keys = ("id", "kind", "name", "status", "progress", "speed", "message", "out_name", "out_path", "size", "error", "indet")
    return {k: job.get(k) for k in keys}


def worker():
    global OUT_DIR
    while True:
        job = QUEUE.get()
        out = None
        try:
            if job["cancel"]:
                job["status"] = "cancelled"
                continue
            if not FFMPEG or not FFPROBE:
                raise RuntimeError("ffmpeg belum terpasang. Jalankan: pkg install ffmpeg")
            job["status"] = "running"
            job["message"] = "Memulai"
            OUT_DIR = pick_out_dir()
            stem = safe_stem(job["name"])
            stamp = time.strftime("%H%M%S")
            log("Mulai %s: %s" % (job["kind"], job["name"]))
            if job["kind"] == "video":
                out = os.path.join(OUT_DIR, "%s_HD_%s.mp4" % (stem, stamp))
                process_video(job, job["src"], job["opts"], out)
            else:
                ext = ".png" if job["opts"].get("format") == "png" else ".jpg"
                out = os.path.join(OUT_DIR, "%s_HD_%s%s" % (stem, stamp, ext))
                process_image(job, job["src"], job["opts"], out)
            job["out_path"] = out
            job["out_name"] = os.path.basename(out)
            job["size"] = os.path.getsize(out)
            job["progress"] = 1.0
            job["message"] = "Selesai"
            job["status"] = "done"
            log("Selesai: " + out)
        except Cancelled:
            job["status"] = "cancelled"
            job["message"] = "Dibatalkan"
            log("Dibatalkan: " + job["name"])
            if out and os.path.exists(out):
                os.remove(out)
        except Exception as e:
            job["status"] = "error"
            job["error"] = str(e)
            log("Gagal: %s (%s)" % (job["name"], e))
            if out and os.path.exists(out):
                try:
                    os.remove(out)
                except OSError:
                    pass
        finally:
            job["proc"] = None
            try:
                os.remove(job["src"])
            except OSError:
                pass


def mimetype(path):
    return mimetypes.guess_type(path)[0] or "application/octet-stream"


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "HDTools"

    def log_message(self, *a):
        pass

    def send_json(self, obj, code=200):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def send_bytes(self, b, ctype):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def job_from_path(self, prefix, path):
        jid = path[len(prefix):]
        return JOBS.get(jid) if re.fullmatch(r"[0-9a-f]{10}", jid) else None

    def do_GET(self):
        try:
            u = urlparse(self.path)
            p = u.path
            q = parse_qs(u.query)
            if p in ("/", "/index.html"):
                self.send_bytes(PAGE.encode(), "text/html; charset=utf-8")
            elif p == "/favicon.ico":
                self.send_response(204)
                self.send_header("Content-Length", "0")
                self.end_headers()
            elif p == "/api/info":
                self.send_json({"ffmpeg": bool(FFMPEG and FFPROBE), "x264": HAS_X264, "out_dir": OUT_DIR, "domain": DOMAIN})
            elif p == "/api/logs":
                try:
                    since = int(q.get("since", ["0"])[0])
                except ValueError:
                    since = 0
                lines, seq = read_logs(since)
                self.send_json({"lines": lines, "seq": seq})
            elif p.startswith("/api/job/"):
                job = self.job_from_path("/api/job/", p)
                self.send_json(public(job) if job else {"error": "Job tidak ada"}, 200 if job else 404)
            elif p.startswith("/api/file/"):
                job = self.job_from_path("/api/file/", p)
                if not job or job.get("status") != "done" or not os.path.exists(job["out_path"]):
                    self.send_json({"error": "File tidak ada"}, 404)
                else:
                    self.serve_file(job["out_path"], job["out_name"], "dl" in q)
            else:
                self.send_json({"error": "Tidak ditemukan"}, 404)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def serve_file(self, path, name, download):
        size = os.path.getsize(path)
        start, end, code = 0, size - 1, 200
        rng = self.headers.get("Range")
        m = re.match(r"bytes=(\d*)-(\d*)$", rng or "")
        if m:
            s, e = m.groups()
            if s == "" and e != "":
                start = max(size - int(e), 0)
            else:
                if s != "":
                    start = int(s)
                if e != "":
                    end = min(int(e), size - 1)
            if start > end or start >= size:
                self.send_response(416)
                self.send_header("Content-Range", "bytes */%d" % size)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            code = 206
        length = end - start + 1
        self.send_response(code)
        self.send_header("Content-Type", mimetype(path))
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if code == 206:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        if download:
            self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(name))
        self.end_headers()
        with open(path, "rb") as f:
            f.seek(start)
            left = length
            while left > 0:
                chunk = f.read(min(1 << 20, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)

    def fail(self, msg, code=400):
        self.close_connection = True
        self.send_json({"error": msg}, code)

    def do_POST(self):
        try:
            u = urlparse(self.path)
            p = u.path
            q = parse_qs(u.query)
            if p == "/api/process":
                self.handle_process(q)
            elif p.startswith("/api/cancel/"):
                job = self.job_from_path("/api/cancel/", p)
                if not job:
                    return self.fail("Job tidak ada", 404)
                job["cancel"] = True
                proc = job.get("proc")
                if proc:
                    try:
                        proc.terminate()
                    except OSError:
                        pass
                self.send_json({"ok": True})
            else:
                self.fail("Tidak ditemukan", 404)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def handle_process(self, q):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0:
            return self.fail("Tidak ada file")
        name = os.path.basename(unquote(self.headers.get("X-Filename", "file")))
        kind = q.get("kind", [""])[0]
        ext = os.path.splitext(name)[1].lower()
        if kind not in ("video", "image") or ext not in (VIDEO_EXT if kind == "video" else IMAGE_EXT):
            return self.fail("Format file tidak didukung")
        try:
            opts = json.loads(q.get("o", ["{}"])[0])
            if not isinstance(opts, dict):
                opts = {}
        except ValueError:
            opts = {}
        os.makedirs(UPLOAD_DIR, exist_ok=True)
        if shutil.disk_usage(UPLOAD_DIR).free < length * 3:
            return self.fail("Penyimpanan tidak cukup", 507)
        jid = uuid.uuid4().hex[:10]
        path = os.path.join(UPLOAD_DIR, jid + ext)
        left = length
        with open(path, "wb") as f:
            while left > 0:
                chunk = self.rfile.read(min(1 << 20, left))
                if not chunk:
                    break
                f.write(chunk)
                left -= len(chunk)
        if left > 0:
            os.remove(path)
            return self.fail("Unggahan terputus")
        job = {"id": jid, "kind": kind, "name": name, "status": "queued", "progress": 0.0, "speed": "",
               "message": "Menunggu antrean", "src": path, "opts": opts, "proc": None, "cancel": False,
               "indet": kind == "image", "error": None, "out_path": None, "out_name": None, "size": 0}
        JOBS[jid] = job
        QUEUE.put(job)
        log("Diterima: %s (%.1f MB)" % (name, length / 1048576))
        self.send_json({"id": jid})


def map_domain(domain):
    if not shutil.which("su"):
        log("Akses root tidak ada, domain %s tidak bisa dipetakan. Pakai alamat lokal." % domain)
        return
    tmp = "/data/local/tmp/hd_hosts"
    cmd = ("cp /system/etc/hosts %s && echo '127.0.0.1 %s' >> %s && mount -o bind %s /system/etc/hosts"
           % (tmp, domain, tmp, tmp))
    r = subprocess.run(["su", "-c", cmd], capture_output=True, text=True)
    if r.returncode == 0:
        log("Domain %s dipetakan ke 127.0.0.1" % domain)
        atexit.register(lambda: subprocess.run(["su", "-c", "umount /system/etc/hosts"], capture_output=True))
    else:
        log("Pemetaan domain gagal: " + (r.stderr.strip()[:120] or "tanpa pesan"))


def wake_lock():
    if shutil.which("termux-wake-lock"):
        subprocess.run(["termux-wake-lock"], capture_output=True)
        atexit.register(lambda: subprocess.run(["termux-wake-unlock"], capture_output=True))
        log("Wake lock aktif, server tidak ikut tertidur")


def clean_uploads():
    if not os.path.isdir(UPLOAD_DIR):
        return
    now = time.time()
    for n in os.listdir(UPLOAD_DIR):
        p = os.path.join(UPLOAD_DIR, n)
        try:
            if now - os.path.getmtime(p) > 86400:
                os.remove(p)
        except OSError:
            pass


def main():
    global DOMAIN, PORT, OUT_DIR
    ap = argparse.ArgumentParser(description="HD Tools untuk video dan foto")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--lan", action="store_true")
    ap.add_argument("--domain", default="hd.tools.com")
    ap.add_argument("--map-domain", action="store_true")
    args = ap.parse_args()
    DOMAIN = args.domain
    PORT = args.port
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    clean_uploads()
    OUT_DIR = pick_out_dir()
    host = "0.0.0.0" if args.lan else args.host
    try:
        server = ThreadingHTTPServer((host, PORT), Handler)
    except OSError as e:
        print("Port %d tidak bisa dipakai (%s). Mungkin server sudah berjalan." % (PORT, e))
        sys.exit(1)
    server.daemon_threads = True
    ensure_tools()
    wake_lock()
    if args.map_domain:
        map_domain(DOMAIN)
    threading.Thread(target=worker, daemon=True).start()
    log("HD Tools berjalan")
    log("Buka: http://127.0.0.1:%d" % PORT)
    if args.map_domain:
        log("Atau: http://%s:%d" % (DOMAIN, PORT))
    log("Hasil disimpan di: " + OUT_DIR)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


PAGE = r"""<!doctype html>
<html lang="id">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>HD Tools</title>
<style>
:root{--bg:#e9edf0;--sf:#f8fafb;--ink:#101c26;--mut:#586873;--line:#cbd4da;--ac:#2347d9;--on:#fff;--er:#b3261e;--ok:#0f7b5a;color-scheme:light dark}
@media(prefers-color-scheme:dark){:root{--bg:#0e151b;--sf:#16212a;--ink:#e6edf2;--mut:#8b9ba7;--line:#263540;--ac:#7894ff;--on:#0b1220;--er:#ff8a80;--ok:#5fd3a8}}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;padding:env(safe-area-inset-top) 0 env(safe-area-inset-bottom)}
main{max-width:560px;margin:0 auto;padding:20px 16px 48px}
header{display:flex;align-items:baseline;justify-content:space-between;gap:12px;margin-bottom:18px}
h1{margin:0;font-size:28px;font-weight:800;letter-spacing:-.03em}
#stat{font-size:13px;color:var(--mut);text-align:right;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#stat.bad{color:var(--er)}
.tabs{display:flex;gap:22px;border-bottom:1px solid var(--line);margin-bottom:16px}
.tabs button{all:unset;cursor:pointer;padding:8px 0 10px;font-weight:650;color:var(--mut);border-bottom:2px solid transparent;margin-bottom:-1px}
.tabs button.on{color:var(--ink);border-color:var(--ac)}
.drop{display:block;border:1.5px dashed var(--mut);border-radius:14px;padding:22px 16px;cursor:pointer;background:var(--sf)}
.drop b{display:block;font-size:17px}
.drop small{color:var(--mut)}
.drop.has{border-style:solid;border-color:var(--ac)}
#prev{margin-top:12px}
#prev video,#prev img{width:100%;max-height:240px;object-fit:contain;border-radius:10px;background:#000;display:block}
#opts{margin:16px 0;background:var(--sf);border-radius:14px;padding:4px 16px}
.row{padding:12px 0;border-top:1px solid var(--line)}
.row:first-child{border-top:0}
.row.bool{display:flex;align-items:center;justify-content:space-between;gap:16px}
.lab{font-size:14px;color:var(--mut);margin-bottom:8px}
.bool .lab{margin:0;color:var(--ink)}
.seg{display:flex;gap:6px;flex-wrap:wrap}
.seg button{all:unset;cursor:pointer;padding:7px 12px;border-radius:8px;border:1px solid var(--line);font-size:14px;min-height:20px}
.seg button.on{background:var(--ac);color:var(--on);border-color:var(--ac);font-weight:650}
.sw{all:unset;cursor:pointer;flex:none;width:46px;height:28px;border-radius:14px;background:var(--line);position:relative;transition:background .15s}
.sw::after{content:"";position:absolute;top:3px;left:3px;width:22px;height:22px;border-radius:50%;background:var(--sf);transition:transform .15s}
.sw.on{background:var(--ac)}
.sw.on::after{transform:translateX(18px)}
#go,.btn{all:unset;box-sizing:border-box;cursor:pointer;display:block;width:100%;text-align:center;padding:14px;border-radius:12px;background:var(--ac);color:var(--on);font-weight:700}
#go:disabled{opacity:.4;cursor:not-allowed}
.btn.alt{background:transparent;color:var(--ink);border:1px solid var(--line);margin-top:8px}
a.btn{text-decoration:none}
:focus-visible{outline:3px solid var(--ac);outline-offset:2px}
#run,#res{margin-top:20px}
.track{height:8px;border-radius:4px;background:var(--line);overflow:hidden;margin:8px 0}
#bar{height:100%;width:0;background:var(--ac);transition:width .3s}
#bar.ind{width:35%!important;animation:slide 1.1s ease-in-out infinite alternate}
@keyframes slide{from{margin-left:0}to{margin-left:65%}}
#runTxt{font-size:14px;color:var(--mut)}
#media video{width:100%;border-radius:10px;background:#000;display:block}
.cmp{position:relative;border-radius:10px;overflow:hidden;background:#000;touch-action:none}
.cmp img{display:block;width:100%;height:auto}
.cmp .bf{position:absolute;inset:0;height:100%;object-fit:fill}
.cmp .ln{position:absolute;top:0;bottom:0;width:2px;background:#fff;box-shadow:0 0 0 1px #0006;pointer-events:none}
.cmp input{position:absolute;inset:0;width:100%;height:100%;opacity:0;cursor:ew-resize;margin:0}
.cmp .tag{position:absolute;top:8px;padding:2px 8px;border-radius:6px;background:#000a;color:#fff;font-size:12px;pointer-events:none}
#meta{margin:10px 0 2px;font-weight:650;word-break:break-all}
#where{font-size:13px;color:var(--mut);word-break:break-all;margin-bottom:12px}
.err{color:var(--er)}
details{margin-top:28px;font-size:13px;color:var(--mut)}
summary{cursor:pointer}
pre{margin:8px 0 0;max-height:200px;overflow:auto;white-space:pre-wrap;word-break:break-all;background:var(--sf);padding:10px;border-radius:10px;font-size:12px;color:var(--ink)}
@media(prefers-reduced-motion:reduce){*{animation:none!important;transition:none!important}}
</style>
</head>
<body>
<main>
<header><h1>HD Tools</h1><div id="stat">memeriksa server</div></header>
<div class="tabs" role="tablist"><button class="on" data-k="video" role="tab">Video</button><button data-k="image" role="tab">Foto</button></div>
<label class="drop" id="drop"><input type="file" id="file" hidden><b id="dropTxt">Pilih video</b><small id="dropSub">MP4, MKV, MOV, WEBM</small></label>
<div id="prev"></div>
<div id="opts"></div>
<button id="go" disabled>Proses HD</button>
<section id="run" hidden><div id="runTxt" aria-live="polite"></div><div class="track"><div id="bar"></div></div><button class="btn alt" id="cancel">Batalkan</button></section>
<section id="res" hidden><div id="media"></div><div id="meta"></div><div id="where"></div><a class="btn" id="dl">Unduh hasil</a></section>
<details id="logbox"><summary>Log server</summary><pre id="log"></pre></details>
</main>
<script>
const $=s=>document.querySelector(s);
const APP=/HDToolsApp/.test(navigator.userAgent);
const SHARP=["sharp","Ketajaman",[["off","Mati"],["low","Ringan"],["medium","Sedang"],["high","Kuat"]],"medium"];
const mk=a=>({k:a[0],t:a[1],o:a[2],d:a[3]});
const SCHEMA={
 video:[
  {k:"res",t:"Resolusi",o:[["keep","Asli"],["720","720p"],["1080","1080p"],["1440","2K"],["2160","4K"]],d:"1080"},
  mk(SHARP),
  {k:"fps",t:"Kehalusan gerak",o:[["keep","Asli"],["60","60 fps"],["120","120 fps"]],d:"keep"},
  {k:"fpsmode",t:"Cara membuat frame tambahan",o:[["fast","Cepat"],["smooth","Halus, lebih lama"]],d:"fast",when:o=>o.fps!=="keep"},
  {k:"speed",t:"Kecepatan encode",o:[["fast","Cepat"],["balanced","Seimbang"],["quality","Kualitas"]],d:"fast"},
  {k:"clean",t:"Kurangi noise",b:1,d:true},
  {k:"audio",t:"Samakan volume audio",b:1,d:true}
 ],
 image:[
  {k:"ai",t:"Tajamkan dengan AI (lebih lambat)",b:1,d:true},
  {k:"scale",t:"Perbesar",o:[["1","1×"],["2","2×"],["4","4×"]],d:"2"},
  mk(SHARP),
  {k:"format",t:"Format hasil",o:[["jpg","JPG"],["png","PNG"]],d:"jpg"},
  {k:"clean",t:"Kurangi noise",b:1,d:false}
 ]
};
const HINT={video:["Pilih video","MP4, MKV, MOV, WEBM","video/*"],image:["Pilih foto","JPG, PNG, WEBP","image/*"]};
const S={kind:"video",file:null,prev:null,job:null,timer:null,opt:{video:{},image:{}}};
for(const k in SCHEMA)SCHEMA[k].forEach(f=>S.opt[k][f.k]=f.d);
const fmt=n=>n>1048576?(n/1048576).toFixed(1)+" MB":Math.max(1,Math.round(n/1024))+" KB";

function renderOpts(){
 const box=$("#opts");box.innerHTML="";
 const o=S.opt[S.kind];
 SCHEMA[S.kind].forEach(f=>{
  if(f.when&&!f.when(o))return;
  const row=document.createElement("div");row.className="row"+(f.b?" bool":"");
  const lab=document.createElement("div");lab.className="lab";lab.textContent=f.t;row.appendChild(lab);
  if(f.b){
   const b=document.createElement("button");b.type="button";b.className="sw"+(o[f.k]?" on":"");
   b.setAttribute("role","switch");b.setAttribute("aria-checked",String(!!o[f.k]));b.setAttribute("aria-label",f.t);
   b.onclick=()=>{o[f.k]=!o[f.k];renderOpts()};row.appendChild(b);
  }else{
   const seg=document.createElement("div");seg.className="seg";
   f.o.forEach(([v,l])=>{
    const b=document.createElement("button");b.type="button";b.textContent=l;
    if(o[f.k]===v)b.className="on";
    b.onclick=()=>{o[f.k]=v;renderOpts()};seg.appendChild(b);
   });
   row.appendChild(seg);
  }
  box.appendChild(row);
 });
}

function setKind(k){
 S.kind=k;
 document.querySelectorAll(".tabs button").forEach(b=>b.classList.toggle("on",b.dataset.k===k));
 const h=HINT[k];$("#dropTxt").textContent=h[0];$("#dropSub").textContent=h[1];$("#file").accept=h[2];
 clearFile();renderOpts();$("#res").hidden=true;
}
function clearFile(){
 if(S.prev)URL.revokeObjectURL(S.prev);
 S.file=null;S.prev=null;$("#file").value="";$("#prev").innerHTML="";$("#go").disabled=true;$("#drop").classList.remove("has");
 const h=HINT[S.kind];$("#dropTxt").textContent=h[0];$("#dropSub").textContent=h[1];
}
document.querySelectorAll(".tabs button").forEach(b=>b.onclick=()=>{if(!S.timer)setKind(b.dataset.k)});
$("#file").onchange=e=>{
 const f=e.target.files[0];if(!f)return;
 if(S.prev)URL.revokeObjectURL(S.prev);
 S.file=f;S.prev=URL.createObjectURL(f);
 $("#dropTxt").textContent=f.name;$("#dropSub").textContent=fmt(f.size)+" · ketuk untuk ganti";
 $("#drop").classList.add("has");$("#go").disabled=false;
 const p=$("#prev");p.innerHTML="";
 const el=document.createElement(S.kind==="video"?"video":"img");
 el.src=S.prev;if(S.kind==="video"){el.muted=true;el.controls=true;el.playsInline=true;el.preload="metadata"}else el.alt="Pratinjau";
 p.appendChild(el);
};

function lock(on){$("#go").disabled=on||!S.file;$("#file").disabled=on}
function setRun(p,t){
 $("#run").hidden=false;$("#runTxt").textContent=t;
 const b=$("#bar");b.classList.toggle("ind",p<0);if(p>=0)b.style.width=p+"%";
}
function fail(m){
 clearInterval(S.timer);S.timer=null;lock(false);
 $("#run").hidden=false;$("#bar").classList.remove("ind");$("#bar").style.width="0";
 $("#runTxt").innerHTML="";const s=document.createElement("span");s.className="err";s.textContent=m||"Gagal";$("#runTxt").appendChild(s);
}
function go(){
 if(!S.file)return;
 lock(true);$("#res").hidden=true;setRun(0,"Mengunggah");
 const x=new XMLHttpRequest();
 x.open("POST","/api/process?kind="+S.kind+"&o="+encodeURIComponent(JSON.stringify(S.opt[S.kind])));
 x.setRequestHeader("X-Filename",encodeURIComponent(S.file.name));
 x.upload.onprogress=e=>{if(e.lengthComputable){const p=e.loaded/e.total*100;setRun(p,"Mengunggah "+Math.round(p)+"%")}};
 x.onerror=()=>fail("Server tidak terjangkau");
 x.onload=()=>{
  let r={};try{r=JSON.parse(x.responseText)}catch(e){}
  if(x.status!==200)return fail(r.error||"Gagal mengunggah");
  S.job=r.id;S.timer=setInterval(poll,800);poll();
 };
 x.send(S.file);
}
async function poll(){
 try{
  const j=await (await fetch("/api/job/"+S.job)).json();
  if(j.status==="done"){clearInterval(S.timer);S.timer=null;done(j)}
  else if(j.status==="error")fail(j.error)
  else if(j.status==="cancelled")fail("Dibatalkan")
  else{
   const p=j.indet?-1:j.progress*100;
   const t=j.status==="queued"?"Menunggu antrean":j.message+(j.indet?"":" "+Math.round(p)+"%")+(j.speed&&j.speed!=="N/A"?" · "+j.speed:"");
   setRun(p,t);
  }
 }catch(e){}
}
function compare(m,after){
 const w=document.createElement("div");w.className="cmp";
 const a=new Image();a.src=after;a.alt="Hasil HD";
 const b=new Image();b.src=S.prev;b.alt="Asli";b.className="bf";
 const ln=document.createElement("div");ln.className="ln";
 const r=document.createElement("input");r.type="range";r.min=0;r.max=100;r.value=50;r.setAttribute("aria-label","Geser untuk membandingkan asli dan HD");
 const t1=document.createElement("span");t1.className="tag";t1.style.left="8px";t1.textContent="Asli";
 const t2=document.createElement("span");t2.className="tag";t2.style.right="8px";t2.textContent="HD";
 const set=()=>{b.style.clipPath="inset(0 "+(100-r.value)+"% 0 0)";ln.style.left="calc("+r.value+"% - 1px)"};
 r.oninput=set;set();
 [a,b,ln,t1,t2,r].forEach(e=>w.appendChild(e));m.appendChild(w);
}
function done(j){
 lock(false);$("#run").hidden=true;$("#res").hidden=false;
 const url="/api/file/"+j.id,m=$("#media");m.innerHTML="";
 if(j.kind==="video"){const v=document.createElement("video");v.controls=true;v.playsInline=true;v.src=url;m.appendChild(v)}
 else compare(m,url);
 $("#meta").textContent=j.out_name+" · "+fmt(j.size);
 $("#where").textContent="Tersimpan di "+j.out_path;
 const d=$("#dl");d.hidden=APP;d.href=url+"?dl=1";
 $("#res").scrollIntoView({behavior:"smooth",block:"start"});
}
$("#go").onclick=go;
$("#cancel").onclick=()=>{if(S.job)fetch("/api/cancel/"+S.job,{method:"POST"})};

let seq=0;
setInterval(async()=>{
 if(!$("#logbox").open)return;
 try{
  const r=await (await fetch("/api/logs?since="+seq)).json();
  seq=r.seq;if(r.lines.length){const p=$("#log");p.textContent+=r.lines.join("\n")+"\n";p.scrollTop=p.scrollHeight}
 }catch(e){}
},1500);
fetch("/api/info").then(r=>r.json()).then(i=>{
 const s=$("#stat");
 if(!i.ffmpeg){s.textContent="ffmpeg belum terpasang: pkg install ffmpeg";s.classList.add("bad")}
 else s.textContent="Siap · hasil di "+i.out_dir;
}).catch(()=>{$("#stat").textContent="server tidak terjangkau";$("#stat").classList.add("bad")});
setKind("video");
</script>
</body>
</html>
"""


if __name__ == "__main__":
    main()
