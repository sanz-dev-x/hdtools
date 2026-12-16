import getpass
import json
import os
import shutil
import subprocess
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque

GH_USER = "sanz-dev-x"
REPO = "auvetra"
DEFAULT_SRC = "/storage/emulated/0/Download/SANZ"
HOME = os.path.expanduser("~")
TOKEN_FILE = os.path.join(HOME, ".spectra_gh_token")
WORK = os.path.join(HOME, "auvetra_work")
CLEAR_WORK = os.path.join(HOME, "auvetra_clear_work")
ALWAYS_SKIP = {".git", "local.properties"}
OUTPUT_DIRS = {".gradle", "build"}
BASE_DIRS = {"", "app", "innertube"}

BATCH_MAX_BYTES = 30 * 1024 * 1024
BATCH_MAX_FILES = 300
ADD_CHUNK = 100
FILE_LIMIT = 95 * 1024 * 1024
PUSH_RETRIES = 3
WORKFLOW_FILE = "auvetra.yml"
RELEASE_TAG_RE = re.compile(r"^(sx-\d+|v?\d+(\.\d+)+)$", re.IGNORECASE)

GIT_NET = [
    "-c", "http.version=HTTP/1.1",
    "-c", "http.postBuffer=209715200",
    "-c", "http.lowSpeedLimit=0",
    "-c", "http.lowSpeedTime=999999",
    "-c", "pack.threads=1",
]

WORKFLOW = r"""name: Auvetra APK
on: workflow_dispatch
permissions:
  contents: write
jobs:
  build:
    runs-on: ubuntu-latest
    timeout-minutes: 90
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-java@v4
        with:
          java-version: "21"
          distribution: temurin
      - uses: gradle/actions/setup-gradle@v4
      - name: Build APK rilis (bukan debug)
        shell: bash
        env:
          AUVETRA_APP_NAME: Auvetra
          AUVETRA_APPLICATION_ID: com.auvetra.app
        run: |
          chmod +x gradlew
          set -o pipefail
          ./gradlew --console=plain :app:assembleFossAuvetra -x lint 2>&1 | tee build.log
      - if: failure()
        run: |
          echo '```' >> "$GITHUB_STEP_SUMMARY"
          grep -E "^e: |What went wrong|FAILED" -A4 build.log | head -60 >> "$GITHUB_STEP_SUMMARY"
          echo '```' >> "$GITHUB_STEP_SUMMARY"
      - name: Siapkan dan periksa auvetra.apk
        shell: bash
        run: |
          find app/build/outputs -name '*.apk' -print
          APK=$(find app/build/outputs/apk/foss/auvetra -name '*.apk' | head -n 1)
          if [ -z "$APK" ]; then
            echo "APK tidak ditemukan di app/build/outputs/apk/foss/auvetra"
            exit 1
          fi
          case "$APK" in
            *[Dd]ebug*) echo "APK hasil build bernama debug: $APK"; exit 1;;
          esac
          SDK="${ANDROID_HOME:-${ANDROID_SDK_ROOT:-/usr/local/lib/android/sdk}}"
          AAPT2=$(find "$SDK/build-tools" -type f -name aapt2 2>/dev/null | sort -V | tail -n 1)
          if [ -z "$AAPT2" ]; then
            echo "aapt2 tidak ditemukan, pemeriksaan paket dilewati"
          else
            BADGING=$("$AAPT2" dump badging "$APK")
            PKG=$(printf '%s\n' "$BADGING" | sed -n "s/^package: name='\([^']*\)'.*/\1/p" | head -n 1)
            echo "Package APK: $PKG"
            if [ "$PKG" != "com.auvetra.app" ]; then
              echo "Package harus com.auvetra.app, ditemukan: $PKG"
              exit 1
            fi
            if printf '%s\n' "$BADGING" | grep -q "application-debuggable"; then
              echo "APK bersifat debuggable (build debug), rilis dibatalkan."
              exit 1
            fi
          fi
          mkdir -p out
          cp "$APK" out/auvetra.apk
          ls -la out
      - name: Terbitkan rilis
        env:
          GH_TOKEN: ${{ github.token }}
        run: |
          if [ -f VERSION ]; then VERSION=$(tr -d '[:space:]' < VERSION); else VERSION="1.0.0.0.0"; fi
          TAG="v${VERSION}"
          if gh release view "$TAG" >/dev/null 2>&1; then
            gh release upload "$TAG" out/auvetra.apk --clobber
          else
            gh release create "$TAG" out/auvetra.apk --title "Auvetra ${VERSION}" --notes "Versi ${VERSION}" --target "${{ github.sha }}" --latest
          fi
          gh release view "$TAG" --json assets --jq '.assets[].name'
          {
            echo "### APK siap diunduh"
            echo "Versi ${VERSION}"
            echo ""
            echo "[Unduh auvetra.apk](https://github.com/${GITHUB_REPOSITORY}/releases/download/${TAG}/auvetra.apk)"
            echo ""
            echo "[Halaman rilis](https://github.com/${GITHUB_REPOSITORY}/releases/tag/${TAG})"
          } >> "$GITHUB_STEP_SUMMARY"
"""


def load_token():
    if os.path.isfile(TOKEN_FILE):
        with open(TOKEN_FILE) as f:
            saved = f.read().strip()
        if saved:
            return saved
    token = getpass.getpass("Token GitHub (disimpan untuk run berikutnya): ").strip()
    if not token:
        sys.exit("Token kosong")
    with open(TOKEN_FILE, "w") as f:
        f.write(token)
    os.chmod(TOKEN_FILE, 0o600)
    return token


def run(args, cwd, token=None):
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    r = subprocess.run(args, cwd=cwd, capture_output=True, text=True, env=env)
    out = (r.stdout + r.stderr).strip()
    if token:
        out = out.replace(token, "***")
    return r.returncode, out


def parse_args():
    src = DEFAULT_SRC
    repo = REPO
    clean = False
    for a in sys.argv[1:]:
        if a.startswith("--repo="):
            repo = a.split("=", 1)[1]
        elif a == "--hapus-workflow-lain":
            clean = True
        else:
            src = a
    return src, repo, clean


def make_ignore(src):
    def ignore(directory, names):
        rel = os.path.relpath(directory, src)
        rel = "" if rel == "." else rel
        skipped = []
        for n in names:
            if n in ALWAYS_SKIP or n.endswith(".hprof"):
                skipped.append(n)
            elif n in OUTPUT_DIRS and rel in BASE_DIRS:
                skipped.append(n)
        return skipped
    return ignore


def safe_copytree(src, dst, ignore):
    failures = []

    def copy_one(s, d):
        try:
            shutil.copyfile(s, d)
            try:
                shutil.copymode(s, d)
            except OSError:
                pass
        except OSError as e:
            failures.append((os.path.relpath(s, src), str(e)))

    shutil.copytree(src, dst, ignore=ignore, copy_function=copy_one)
    return failures


def list_files(base):
    found = set()
    for dirpath, dirnames, filenames in os.walk(base):
        if ".git" in dirnames:
            dirnames.remove(".git")
        for f in filenames:
            found.add(os.path.relpath(os.path.join(dirpath, f), base))
    return found


def collect_files(base):
    items = []
    too_big = []
    for rel in sorted(list_files(base)):
        try:
            size = os.path.getsize(os.path.join(base, rel))
        except OSError:
            continue
        if size > FILE_LIMIT:
            too_big.append((rel, size))
        else:
            items.append((rel, size))
    return items, too_big


def make_batches(items):
    batches = []
    cur = []
    cur_bytes = 0
    for rel, size in items:
        if cur and (cur_bytes + size > BATCH_MAX_BYTES or len(cur) >= BATCH_MAX_FILES):
            batches.append(cur)
            cur = []
            cur_bytes = 0
        cur.append((rel, size))
        cur_bytes += size
    if cur:
        batches.append(cur)
    return batches


def setup_gradle_project(root, clean):
    required_groups = [
        ("settings.gradle.kts", "settings.gradle"),
        ("gradlew",),
        ("gradle/wrapper/gradle-wrapper.jar",),
        ("app/build.gradle.kts", "app/build.gradle"),
    ]
    missing = [
        " / ".join(group)
        for group in required_groups
        if not any(os.path.exists(os.path.join(root, p)) for p in group)
    ]
    if missing:
        print("PERINGATAN: file proyek tidak lengkap: " + ", ".join(missing))
    wf_dir = os.path.join(root, ".github", "workflows")
    os.makedirs(wf_dir, exist_ok=True)
    # Remove only the legacy Spectra workflow so it cannot be launched by mistake.
    legacy_workflow = os.path.join(wf_dir, "auvetra.yml")
    if os.path.isfile(legacy_workflow):
        os.remove(legacy_workflow)
    if clean:
        for name in os.listdir(wf_dir):
            if name != WORKFLOW_FILE:
                os.remove(os.path.join(wf_dir, name))
    wf_file = os.path.join(wf_dir, WORKFLOW_FILE)
    with open(wf_file, "w", encoding="utf-8") as f:
        f.write(WORKFLOW)
    name_file = os.path.join(root, "app/src/main/res/values/app_name.xml")
    needs_warn = True
    if os.path.isfile(name_file):
        with open(name_file, encoding="utf-8") as f:
            needs_warn = "Auvetra" not in f.read()
    if needs_warn:
        print("PERINGATAN: nama aplikasi Auvetra belum ditemukan di app_name.xml")


def is_auth_error(out):
    low = out.lower()
    keys = ("authentication", "error: 401", "error: 403", "denied", "invalid username")
    return any(k in low for k in keys)


def report_push_fail(out):
    if is_auth_error(out):
        if os.path.isfile(TOKEN_FILE):
            os.remove(TOKEN_FILE)
        print("Token ditolak, token tersimpan dihapus. Jalankan ulang dan masukkan token baru.")
    print("Push gagal:\n" + out)


def push_head(url, token, cwd):
    out = ""
    for attempt in range(1, PUSH_RETRIES + 1):
        code, out = run(
            ["git"] + GIT_NET + ["push", "--force", url, "HEAD:refs/heads/main"],
            cwd,
            token,
        )
        if code == 0:
            return "ok", out
        if is_auth_error(out):
            return "auth", out
        if attempt < PUSH_RETRIES:
            print("  gagal, ulangi %d/%d ..." % (attempt, PUSH_RETRIES - 1))
            time.sleep(3 * attempt)
    return "fail", out


def commit_batch(files, label):
    paths = [f[0] for f in files]
    for i in range(0, len(paths), ADD_CHUNK):
        code, out = run(["git", "add", "-f", "--"] + paths[i:i + ADD_CHUNK], WORK)
        if code != 0:
            return False, out
    code, out = run(["git", "commit", "-q", "-m", label], WORK)
    return code == 0, out


def push_in_batches(batches, url, token):
    queue = deque(batches)
    total_files = sum(len(b) for b in batches)
    pushed = 0
    n = 0
    while queue:
        batch = queue.popleft()
        n += 1
        mb = sum(s for _, s in batch) / 1048576.0
        print("Batch %d: %d file, %.1f MB (terunggah %d/%d)" % (n, len(batch), mb, pushed, total_files))
        ok, out = commit_batch(batch, "upload %d" % n)
        if not ok:
            print("Gagal commit batch:\n" + out)
            return False
        status, out = push_head(url, token, WORK)
        if status == "ok":
            pushed += len(batch)
            continue
        if status == "auth":
            report_push_fail(out)
            return False
        run(["git", "reset", "-q", "HEAD~1"], WORK)
        if len(batch) == 1:
            print("File ini gagal diunggah: " + batch[0][0])
            report_push_fail(out)
            return False
        mid = len(batch) // 2
        queue.appendleft(batch[mid:])
        queue.appendleft(batch[:mid])
        print("  batch dipecah jadi 2 bagian lebih kecil")
    return True


def upload(src, repo, clean):
    if not os.path.isdir(src):
        print("Folder tidak ada: " + src)
        return False
    token = load_token()

    shutil.rmtree(WORK, ignore_errors=True)
    if os.path.isdir(WORK):
        print(
            "Folder kerja lama tidak bisa dihapus bersih: " + WORK +
            "\nHapus manual lalu coba lagi."
        )
        return False
    copy_failures = safe_copytree(src, WORK, ignore=make_ignore(src))
    if copy_failures:
        print("PERINGATAN: %d file gagal disalin dari sumber (tidak akan ikut terunggah):" % len(copy_failures))
        for path, reason in copy_failures[:20]:
            print("  %s -> %s" % (path, reason))

    # Deteksi project Gradle Kotlin maupun Groovy. Jangan hanya cek build.gradle.kts,
    # karena beberapa project memakai build.gradle dan tetap harus mendapat workflow.
    gradle_markers = (
        "settings.gradle.kts",
        "settings.gradle",
        "gradlew",
        os.path.join("app", "build.gradle.kts"),
        os.path.join("app", "build.gradle"),
    )
    if any(os.path.isfile(os.path.join(WORK, marker)) for marker in gradle_markers):
        setup_gradle_project(WORK, clean)
    else:
        print("PERINGATAN: project Gradle tidak terdeteksi; workflow auvetra.yml tidak dibuat.")

    items, too_big = collect_files(WORK)
    if too_big:
        print("PERINGATAN: %d file lebih dari 95 MB, dilewati (batas GitHub 100 MB):" % len(too_big))
        for rel, size in too_big[:20]:
            print("  %s (%.1f MB)" % (rel, size / 1048576.0))
    if not items:
        print("Tidak ada file untuk diunggah.")
        return False

    steps = [
        ["git", "init", "-q", "-b", "main"],
        ["git", "config", "user.name", GH_USER],
        ["git", "config", "user.email", GH_USER + "@users.noreply.github.com"],
        ["git", "commit", "-q", "--allow-empty", "-m", "init"],
    ]
    for step in steps:
        code, out = run(step, WORK)
        if code != 0:
            print("Gagal: " + " ".join(step) + "\n" + out)
            return False

    batches = make_batches(items)
    total_mb = sum(s for _, s in items) / 1048576.0
    print("File: %d (%.1f MB), dibagi %d batch" % (len(items), total_mb, len(batches)))

    url = "https://%s:%s@github.com/%s/%s.git" % (GH_USER, token, GH_USER, repo)
    print("Mengunggah " + src + " ke " + GH_USER + "/" + repo + " (menimpa total isi repo) ...")

    try:
        ok = push_in_batches(batches, url, token)
        if ok:
            code, out = run(["git", "ls-files"], WORK)
            committed = set(out.splitlines())
            print("File di commit: %d dari %d" % (len(committed), len(items)))
    finally:
        shutil.rmtree(os.path.join(WORK, ".git"), ignore_errors=True)

    if not ok:
        print("Upload belum selesai, isi repo bisa jadi baru sebagian. Jalankan ulang untuk mengulang dari awal.")
        return False

    print("Selesai. Repo sekarang persis sama dengan isi folder " + src)
    return True


def clear_repo(repo):
    print()
    print("INI AKAN MENGHAPUS SEMUA FILE & FOLDER di repo %s/%s (branch main)." % (GH_USER, repo))
    print("Repo akan jadi kosong total. Tindakan ini tidak bisa dibatalkan lewat menu ini.")
    confirm = input("Ketik y (huruf kecil) untuk lanjut, selain itu batal: ").strip()
    if confirm != "y":
        print("Dibatalkan, tidak ada yang diubah.")
        return False

    token = load_token()
    shutil.rmtree(CLEAR_WORK, ignore_errors=True)
    if os.path.isdir(CLEAR_WORK):
        print("Folder sementara tidak bisa dibersihkan: " + CLEAR_WORK)
        return False
    os.makedirs(CLEAR_WORK)

    steps = [
        ["git", "init", "-q", "-b", "main"],
        ["git", "config", "user.name", GH_USER],
        ["git", "config", "user.email", GH_USER + "@users.noreply.github.com"],
        ["git", "commit", "-q", "--allow-empty", "-m", "kosongkan repo"],
    ]
    for step in steps:
        code, out = run(step, CLEAR_WORK)
        if code != 0:
            shutil.rmtree(CLEAR_WORK, ignore_errors=True)
            print("Gagal: " + " ".join(step) + "\n" + out)
            return False

    url = "https://%s:%s@github.com/%s/%s.git" % (GH_USER, token, GH_USER, repo)
    print("Mengosongkan " + GH_USER + "/" + repo + " ...")
    status, out = push_head(url, token, CLEAR_WORK)
    shutil.rmtree(CLEAR_WORK, ignore_errors=True)

    if status != "ok":
        report_push_fail(out)
        return False

    print("Selesai. Repo " + GH_USER + "/" + repo + " sekarang kosong (branch main tanpa file apa pun).")
    return True


def gh_api(method, path, token, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request("https://api.github.com" + path, data=data, method=method)
    req.add_header("Authorization", "Bearer " + token)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    req.add_header("User-Agent", "auvetra-upload")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read().decode()
            return r.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        raw = e.read().decode()
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, {"message": raw}
    except (urllib.error.URLError, OSError) as e:
        return 0, {"message": str(e)}


def latest_run(base, token):
    status, data = gh_api(
        "GET",
        base + "/workflows/%s/runs?event=workflow_dispatch&per_page=1" % WORKFLOW_FILE,
        token,
    )
    runs = data.get("workflow_runs") if status == 200 else None
    return runs[0] if runs else None


def run_workflow(repo):
    token = load_token()
    base = "/repos/%s/%s/actions" % (GH_USER, repo)

    # Pastikan GitHub benar-benar sudah mengenali workflow dari branch default.
    status, workflow = gh_api(
        "GET", base + "/workflows/%s" % WORKFLOW_FILE, token
    )
    if status != 200:
        print("Workflow %s belum terdaftar di GitHub (HTTP %s): %s" % (
            WORKFLOW_FILE, status, workflow.get("message", "")
        ))
        print("Periksa apakah file .github/workflows/%s sudah ada di branch main." % WORKFLOW_FILE)
        return False

    workflow_id = workflow.get("id")
    if not workflow_id:
        print("GitHub menemukan workflow, tetapi ID workflow tidak tersedia.")
        return False

    before = latest_run(base, token)
    before_id = before["id"] if before else None

    status, data = gh_api(
        "POST", base + "/workflows/%s/dispatches" % workflow_id, token, {"ref": "main"}
    )
    if status != 204:
        msg = data.get("message", "")
        if status == 401:
            if os.path.isfile(TOKEN_FILE):
                os.remove(TOKEN_FILE)
            print("Token ditolak, token tersimpan dihapus. Jalankan ulang dengan token baru.")
        elif status == 403:
            print("Ditolak (403). Token butuh izin 'workflow' (classic) atau 'Actions: write' (fine-grained). " + msg)
        elif status == 404:
            print("Workflow %s tidak ditemukan di branch main. Jalankan menu 1 dulu. %s" % (WORKFLOW_FILE, msg))
        elif status == 422:
            print("Workflow tidak punya trigger workflow_dispatch atau ref tidak valid. " + msg)
        else:
            print("Gagal memicu workflow (HTTP %s): %s" % (status, msg))
        return False

    print("Workflow dipicu. Menunggu run muncul ...")
    for _ in range(5):
        time.sleep(4)
        run_info = latest_run(base, token)
        if run_info and run_info["id"] != before_id:
            print("Run #%s: %s" % (run_info.get("run_number"), run_info.get("status")))
            print(run_info.get("html_url"))
            return True
    print("Run belum terlihat di API. Cek: https://github.com/%s/%s/actions" % (GH_USER, repo))
    return True


def is_auvetra_release(rel):
    name = (rel.get("name") or "").strip().lower()
    tag = (rel.get("tag_name") or "").strip()
    return name.startswith("auvetra") or tag.lower().startswith("auvetra-")


def list_releases(repo, token):
    releases = []
    page = 1
    while True:
        status, data = gh_api(
            "GET",
            "/repos/%s/%s/releases?per_page=100&page=%d" % (GH_USER, repo, page),
            token,
        )
        if status != 200 or not isinstance(data, list):
            msg = data.get("message", "") if isinstance(data, dict) else ""
            return None, status, msg
        if not data:
            return releases, 200, ""
        releases.extend(data)
        page += 1


def delete_releases(repo):
    token = load_token()
    releases, status, msg = list_releases(repo, token)
    if releases is None:
        if status == 401:
            if os.path.isfile(TOKEN_FILE):
                os.remove(TOKEN_FILE)
            print("Token ditolak, token tersimpan dihapus. Jalankan ulang dengan token baru.")
        else:
            print("Gagal membaca daftar release (HTTP %s): %s" % (status, msg))
        return False

    targets = [r for r in releases if is_auvetra_release(r)]
    skipped = len(releases) - len(targets)
    if not targets:
        print("Tidak ada release Auvetra di %s/%s." % (GH_USER, repo))
        return True

    print()
    print("Release Auvetra yang akan dihapus di %s/%s: %d" % (GH_USER, repo, len(targets)))
    for r in targets[:30]:
        print("  - %s (%s)" % (r.get("tag_name"), r.get("name") or "tanpa nama"))
    if len(targets) > 30:
        print("  ... dan %d lainnya" % (len(targets) - 30))
    if skipped:
        print("Release lain yang tidak dikenali sebagai rilis Auvetra (dibiarkan): %d" % skipped)
    print("Tag git dari release ini ikut dihapus. Tindakan ini tidak bisa dibatalkan.")
    confirm = input("Ketik y (huruf kecil) untuk lanjut, selain itu batal: ").strip()
    if confirm != "y":
        print("Dibatalkan, tidak ada yang dihapus.")
        return False

    deleted = 0
    failed = 0
    for r in targets:
        tag = r.get("tag_name") or ""
        st, data = gh_api("DELETE", "/repos/%s/%s/releases/%s" % (GH_USER, repo, r.get("id")), token)
        if st == 204:
            deleted += 1
            print("Dihapus: " + tag)
        else:
            failed += 1
            print("Gagal hapus %s (HTTP %s): %s" % (tag, st, data.get("message", "")))
            if st == 401:
                if os.path.isfile(TOKEN_FILE):
                    os.remove(TOKEN_FILE)
                print("Token ditolak, token tersimpan dihapus. Proses dihentikan.")
                break
            if st == 403:
                print("Token butuh izin 'Contents: write' (fine-grained) atau 'repo' (classic). Proses dihentikan.")
                break
            continue
        if tag:
            gh_api("DELETE", "/repos/%s/%s/git/refs/tags/%s" % (GH_USER, repo, urllib.parse.quote(tag, safe="")), token)

    print("Selesai. %d release dihapus, %d gagal." % (deleted, failed))
    return failed == 0


def menu():
    src, repo, clean = parse_args()
    while True:
        print()
        print("=== Auvetra Upload Menu ===")
        print("Repo aktif  : %s/%s" % (GH_USER, repo))
        print("Folder lokal: %s" % src)
        print("1. Hapus isi repo > Upload project > Run workflow")
        print("2. Hapus semua release Auvetra")
        print("3. Keluar")
        choice = input("Pilih (1/2/3): ").strip()

        if choice == "1":
            print("\n[1/3] Menghapus isi repository...")
            if not clear_repo(repo):
                print("Proses dihentikan karena repository gagal dikosongkan atau dibatalkan.")
                continue

            print("\n[2/3] Mengunggah project dari path...")
            if not upload(src, repo, clean):
                print("Proses dihentikan karena upload gagal.")
                continue

            print("\n[3/3] Menjalankan workflow %s..." % WORKFLOW_FILE)
            run_workflow(repo)

        elif choice == "2":
            delete_releases(repo)

        elif choice == "3":
            print("Selesai.")
            break
        else:
            print("Pilihan tidak dikenal, coba lagi.")


menu()

