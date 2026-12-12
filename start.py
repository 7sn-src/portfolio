import os, sys, subprocess, runpy, pathlib

root = pathlib.Path(__file__).resolve().parent

# Use the real disk for temp files instead of the small /tmp
tmp = root / "tmp"
tmp.mkdir(exist_ok=True)
os.environ["TMPDIR"] = str(tmp)

prefix = root / ".local"
req = root / "requirements-app.txt"
if req.exists():
    subprocess.check_call([
        sys.executable, "-m", "pip", "install",
        "--disable-pip-version-check", "--no-warn-script-location",
        "--no-cache-dir", "-q",
        "--prefix", str(prefix),
        "-r", str(req),
    ], env=os.environ)

site = prefix / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
sys.path.insert(0, str(site))
sys.path.insert(0, str(root))

runpy.run_path(str(root / "bot.py"), run_name="__main__")