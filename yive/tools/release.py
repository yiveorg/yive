"""Build a release and put it on the site.

    python tools/release.py            run the tests, build, update ../site
    python tools/release.py --no-test  skip the tests
    python tools/release.py --site=DIR update a different copy of the site

Then commit, tag vX.Y.Z, push, and put it live:
    python tools/release.py --publish [--notes=FILE]
This builds the web wallet, deploys yive.org and wallet.yive.org, checks every
live file against the build, and makes the GitHub release. FILE holds the list
of changes for the release text.

Needs Rust, and once:
    rustup target add x86_64-unknown-linux-musl x86_64-unknown-linux-gnu
    pip install ziglang==0.13.0 cargo-zigbuild
and for --publish: Node.js (for the Vercel command line), logged in with
"npx vercel login", and the GitHub command line, logged in with "gh auth login".
"""
import hashlib, io, json, os, re, shutil, subprocess, sys, tarfile, tempfile, time, urllib.request, zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PUBLISH = "--publish" in sys.argv
NOTES = next((Path(a[8:]) for a in sys.argv if a.startswith("--notes=")), None)
VERCEL_SCOPE = "gridflames-projects"
PROJECTS = {"site": ("yive", "https://yive.org"), "wallet": ("yive-wallet", "https://wallet.yive.org")}
REPO = "yiveorg/yive"
SITE = next((Path(a[7:]) for a in sys.argv if a.startswith("--site=")), ROOT.parent / "site")
OUT = SITE / "download"
LINUX = "x86_64-unknown-linux-musl"
DESKTOP = "x86_64-unknown-linux-gnu"  # the window needs the system's graphics libraries

def run(*cmd, env=None, cwd=None):
    print(">", " ".join(map(str, cmd)), flush=True)
    subprocess.run(cmd, cwd=cwd or ROOT, check=True, env={**os.environ, **(env or {})})

def build_env(*flags):
    # Keep local folder names, which can contain a person's name, out of the files.
    cargo = Path(os.environ.get("CARGO_HOME", Path.home() / ".cargo"))
    flags = [*flags, f"--remap-path-prefix={ROOT}=yive", f"--remap-path-prefix={cargo}=cargo"]
    return {"CARGO_ENCODED_RUSTFLAGS": "\x1f".join(flags), "CARGO_TARGET_DIR": str(ROOT / "target" / "dist")}

VERSION = re.search(r'^version = "(.+?)"', (ROOT / "Cargo.toml").read_text(), re.M)[1]
# Every file name carries the version, so people can tell downloads apart.
EXE, D_EXE = f"yive-{VERSION}.exe", f"yived-{VERSION}.exe"
DESK, D_LINUX, SRC = f"yive-{VERSION}-linux-x64", f"yived-{VERSION}-linux-x64", f"yive-{VERSION}-src.zip"
TAR = DESK + ".tar.gz"
files = {"sha-exe": EXE, "sha-d": D_EXE, "sha-desktop": TAR, "sha-linux": D_LINUX, "sha-src": SRC}
me = Path.home().name.lower().encode()

# ---- put it live ----------------------------------------------------------------
def git_bash():
    # On Windows a plain "bash" can be the WSL one in System32, which cannot run
    # this; the one that comes with Git can.
    if os.name == "nt" and (git := shutil.which("git")):
        for d in Path(git).resolve().parents:
            if (c := d / "bin" / "bash.exe").is_file() and (d / "usr").is_dir():
                return str(c)
    return shutil.which("bash") or sys.exit("bash was not found. Install Git.")

def publish_steps():
    run(git_bash(), "tools/wallet.sh")
    wasm = (ROOT.parent / "wallet" / "pkg" / "yive_bg.wasm").read_bytes().lower()
    if b"users\\" + me in wasm or b"users/" + me in wasm:
        sys.exit("The web wallet contains your home folder name. Not releasing.")
    npx = shutil.which("npx") or sys.exit("npx was not found. Install Node.js.")
    stage = Path(tempfile.gettempdir()) / "yive-publish"
    for name, (project, url) in PROJECTS.items():
        # Deploy a copy from outside the Git folder: Vercel refuses to deploy a Git
        # folder whose last commit author is not on the Vercel team.
        src, dst = SITE if name == "site" else ROOT.parent / "wallet", stage / name
        shutil.rmtree(dst, ignore_errors=True)
        shutil.copytree(src, dst, ignore=shutil.ignore_patterns(".vercel", ".env*", ".gitignore"))
        run(npx, "vercel", "link", "--yes", "--project", project, "--scope", VERCEL_SCOPE, cwd=dst)
        for env in dst.glob(".env*"):  # login tokens Vercel writes; never upload them
            env.unlink()
        run(npx, "vercel", "deploy", "--prod", "--yes", "--scope", VERCEL_SCOPE, cwd=dst)
        # Hidden files, such as the .gitignore Vercel adds, and vercel.json are not served.
        served = lambda p: p.is_file() and not any(x.startswith(".") for x in p.relative_to(dst).parts) and p.name != "vercel.json"
        def differ(f):
            req = urllib.request.Request(f"{url}/{f.relative_to(dst).as_posix()}", headers={"User-Agent": "yive-release"})
            with urllib.request.urlopen(req) as r:
                return r.read() != f.read_bytes()
        bad = [f for f in sorted(p for p in dst.rglob("*") if served(p)) if differ(f)]
        # Right after a deploy the old copy can still be served for a few seconds.
        for _ in range(6):
            if not bad:
                break
            time.sleep(10)
            bad = [f for f in bad if differ(f)]
        bad = [f.relative_to(dst).as_posix() for f in bad]
        if bad:
            sys.exit(f"{url} does not match the build: {', '.join(bad)}")
        print(f"{url}: every file matches.")

    text = f"Yive {VERSION}. The same files are on https://yive.org.\n\n"
    if NOTES:
        text += NOTES.read_text(encoding="utf8").strip() + "\n\n"
    text += ("**Check your download** against these SHA-256 values. They are published both here and on yive.org.\n\n"
             "```\n" + (OUT / "SHA256SUMS.txt").read_text() + "```\n")
    notes_file = stage / "notes.md"
    notes_file.write_text(text, encoding="utf8")
    run("gh", "release", "create", f"v{VERSION}", "-R", REPO, "-t", f"Yive {VERSION}", "-F", str(notes_file),
        *[str(OUT / f) for f in (*files.values(), "SHA256SUMS.txt")])
    print(f"Yive {VERSION} is live.")

def publish():
    # The release must match what is on GitHub and in the download folder.
    tag = subprocess.run(["git", "ls-remote", "--tags", f"https://github.com/{REPO}.git", f"v{VERSION}"],
                         capture_output=True, text=True, check=True).stdout
    if not tag.strip():
        sys.exit(f"Tag v{VERSION} is not on GitHub yet. Commit, tag v{VERSION} and push first.")
    if NOTES and not NOTES.is_file():
        sys.exit(f"{NOTES} does not exist.")
    sums = (OUT / "SHA256SUMS.txt").read_text() if (OUT / "SHA256SUMS.txt").exists() else ""
    for f in files.values():
        if not (OUT / f).is_file() or f"{hashlib.sha256((OUT / f).read_bytes()).hexdigest()}  {f}" not in sums:
            sys.exit(f"{f} is missing or does not match SHA256SUMS.txt. Run tools/release.py first.")
    publish_steps()

if PUBLISH:
    publish()
    sys.exit(0)
if "--no-test" not in sys.argv:
    run("cargo", "test", "--release", "--locked")
win = build_env("-Ctarget-feature=+crt-static", "-Clink-arg=/PDBALTPATH:%_PDB%")
run("cargo", "build", "--release", "--locked", "--bins", env=win)
run("cargo", "build", "--release", "--locked", "--no-default-features", "--features", "node", "--bin", "yived", "--target", LINUX,
    env=build_env("-Clinker=rust-lld"))
# glibc 2.28 is from 2018, so this runs on any current desktop. File managers only
# open a program on double-click if it is not position independent.
run("cargo", "zigbuild", "--release", "--locked", "--bin", "yive", "--target", DESKTOP + ".2.28",
    env=build_env("-Crelocation-model=static"))

OUT.mkdir(parents=True, exist_ok=True)
# Only the current version is served. Older ones stay in the GitHub releases.
for old in OUT.iterdir():
    old.unlink()
dist = ROOT / "target" / "dist"
shutil.copy(dist / "release" / "yive.exe", OUT / EXE)
shutil.copy(dist / "release" / "yived.exe", OUT / D_EXE)
shutil.copy(dist / LINUX / "release" / "yived", OUT / D_LINUX)
desktop = (dist / DESKTOP / "release" / "yive").read_bytes()
with tarfile.open(OUT / TAR, "w:gz") as t:  # keeps the "may run" permission
    info = tarfile.TarInfo(f"{DESK}/yive")
    info.size, info.mode, info.mtime = len(desktop), 0o755, 1767225600
    t.addfile(info, io.BytesIO(desktop))

with zipfile.ZipFile(OUT / SRC, "w", zipfile.ZIP_DEFLATED) as z:
    for p in sorted(ROOT.rglob("*")):
        rel = p.relative_to(ROOT)
        if p.is_file() and rel.parts[0] not in ("target", ".git") and "__pycache__" not in rel.parts:
            info = zipfile.ZipInfo(f"yive-{VERSION}/{rel.as_posix()}", (2026, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, p.read_bytes())

for f in (EXE, D_EXE, D_LINUX):
    if b"users\\" + me in (data := (OUT / f).read_bytes().lower()) or b"users/" + me in data:
        sys.exit(f"{f} contains your home folder name. Not releasing.")
if b"users\\" + me in desktop.lower() or b"users/" + me in desktop.lower():
    sys.exit("The Linux window version contains your home folder name. Not releasing.")

sha = lambda f: hashlib.sha256((OUT / f).read_bytes()).hexdigest()
values = {k: sha(f) for k, f in files.items()}
(OUT / "SHA256SUMS.txt").write_text("".join(f"{values[k]}  {f}\n" for k, f in files.items()), newline="\n")
values["version"] = VERSION
values["exe-size"] = f"{(OUT / EXE).stat().st_size / 1e6:.1f} MB"
page = (SITE / "index.html").read_text(encoding="utf8")
for k, v in values.items():
    page, n = re.subn(rf'(data-r="{k}">)[^<]*', rf"\g<1>{v}", page)
    assert n, f"{k} is not on the page"
# File names on the page, with or without an older version in them.
V = r"(?:-\d+\.\d+\.\d+)?"
for pattern, name in [(rf"\byive{V}\.exe", EXE), (rf"\byived{V}\.exe", D_EXE), (rf"\byive{V}-linux-x64", DESK),
                      (rf"\byived{V}-linux-x64", D_LINUX), (rf"\byive{V}-src\.zip", SRC)]:
    page, n = re.subn(pattern, name, page)
    assert n, f"{name} is not on the page"
(SITE / "index.html").write_text(page, encoding="utf8", newline="\n")

# Links without a version always lead to the newest one.
cfg_path = SITE / "vercel.json"
cfg = json.loads(cfg_path.read_text()) if cfg_path.exists() else {}
stable = {"yive.exe": EXE, "yived.exe": D_EXE, "yive-linux-x64.tar.gz": TAR, "yived-linux-x64": D_LINUX, "yive-src.zip": SRC}
cfg["redirects"] = [{"source": f"/download/{a}", "destination": f"/download/{b}", "permanent": False} for a, b in stable.items()]
cfg["redirects"].append({"source": "/wallet", "destination": "https://wallet.yive.org", "permanent": False})
cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", newline="\n")
print((OUT / "SHA256SUMS.txt").read_text())
print("Next: commit, tag v" + VERSION + ", push, then run tools/release.py --publish")
