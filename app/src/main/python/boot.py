import os, subprocess, threading
import hd

shell = None

def start(native, base):
    os.environ["HD_FFMPEG"] = native + "/libffmpeg.so"
    os.environ["HD_FFPROBE"] = native + "/libffprobe.so"
    root = base + "/youtubedl-android/packages/"
    os.environ["LD_LIBRARY_PATH"] = root + "python/usr/lib:" + root + "ffmpeg/usr/lib"
    server = hd.ThreadingHTTPServer(("127.0.0.1", 0), hd.Handler)
    server.daemon_threads = True
    os.makedirs(hd.UPLOAD_DIR, exist_ok=True)
    hd.clean_uploads()
    hd.MODEL_PATH = base + "/models/realesr-general-x4v3.npz"
    hd.OUT_DIR = hd.pick_out_dir()
    hd.ensure_tools()
    threading.Thread(target=hd.worker, daemon=True).start()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    hd.log("Siap. Hasil disimpan di: " + hd.OUT_DIR)
    return server.server_address[1]

def poll(since):
    lines, seq = hd.read_logs(since)
    return "%d\n%s" % (seq, "".join(x + "\n" for x in lines))

def run(cmd):
    global shell
    if cmd == "stop":
        if shell:
            shell.kill()
        return
    def work():
        global shell
        hd.log("$ " + cmd)
        pre = 'ffmpeg(){ "$HD_FFMPEG" "$@"; }; ffprobe(){ "$HD_FFPROBE" "$@"; }\n'
        shell = subprocess.Popen(["/system/bin/sh", "-c", pre + cmd], cwd=hd.OUT_DIR, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
        for line in shell.stdout:
            hd.log(line.rstrip())
        hd.log("[selesai, kode %d]" % shell.wait())
    threading.Thread(target=work, daemon=True).start()
