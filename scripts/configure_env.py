"""Safely build/update the project's .env from another env file.

    python scripts/configure_env.py path/to/uploaded.env [--target .env] [--dry-run]

Guarantees: the existing target is backed up first (.env.bak-<time>, git-ignored, chmod 600); values are copied unchanged;
unrelated keys already in the target are preserved; a real credential is NEVER replaced by an empty value; nothing secret
is ever printed (only variable names and pass/fail results).
"""
from __future__ import annotations

import argparse
import io
import os
import re
import shutil
import sys
from datetime import datetime
from pathlib import Path

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent.parent
CREDENTIAL = re.compile(r"(TOKEN|KEY|SECRET|PASSWORD|COOKIE)", re.I)
REQUIRED = ["DISCORD_BOT_TOKEN", "AUTHORIZED_USER_ID", "FINNHUB_API_KEY"]
_LINE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$")


def _fmt(value: str) -> str:
    return f'"{value}"' if re.search(r"[\s#]", value) else value


def merge_env(existing: str | None, src: str) -> tuple[str, dict]:
    """Return (new .env text, report of VARIABLE NAMES). Source lines are copied verbatim (comments included)."""
    ex = {k: (v or "") for k, v in dotenv_values(stream=io.StringIO(existing or "")).items()}
    sv = {k: (v or "") for k, v in dotenv_values(stream=io.StringIO(src)).items()}
    kept, seen, out = [], set(), []
    for line in src.splitlines():
        m = _LINE.match(line)
        if m:
            k = m.group(1)
            seen.add(k)
            if CREDENTIAL.search(k) and not sv.get(k, "").strip() and ex.get(k, "").strip():
                out.append(f"{k}={_fmt(ex[k])}")  # never blank out a real credential
                kept.append(k)
                continue
        out.append(line)
    extra = [k for k in ex if k not in seen]
    if extra:
        out += ["", "# preserved from the previous .env"] + [f"{k}={_fmt(ex[k])}" for k in extra]
    report = {"kept_existing_credentials": kept, "preserved_unrelated": extra,
              "added": [k for k in sv if k not in ex], "changed": [k for k in sv if k in ex and ex[k] != sv[k] and k not in kept],
              "unchanged": [k for k in sv if k in ex and ex[k] == sv[k]]}
    return "\n".join(out) + "\n", report


def validate(text: str) -> list[tuple[str, str]]:
    """(level, message) pairs; messages never contain values. Uses the application's own Config loader."""
    sys.path.insert(0, str(ROOT))
    from config import Config, ConfigError

    v = {k: (x or "").strip() for k, x in dotenv_values(stream=io.StringIO(text)).items()}
    res: list[tuple[str, str]] = []
    for k in REQUIRED:
        if k == "FINNHUB_API_KEY" and v.get("FINNHUB_API_KEYS"):
            continue  # a key list satisfies it
        res.append(("ok" if v.get(k) else "MISSING", f"{k} {'present' if v.get(k) else 'is missing/empty'}"))
    if not (v.get("AUTHORIZED_GUILD_ID") or v.get("DISCORD_GUILD_ID")):
        res.append(("MISSING", "AUTHORIZED_GUILD_ID (or DISCORD_GUILD_ID) is missing"))
    for k, x in sorted(v.items()):
        if k.endswith("_ID") and x:
            good = x.isdigit() and 17 <= len(x) <= 20
            res.append(("ok" if good else "INVALID", f"{k} {'is a valid snowflake integer' if good else 'is not a valid Discord ID (digits only, 17-20 long)'}"))
    tok = v.get("DISCORD_BOT_TOKEN", "")
    if tok:
        p = tok.split(".")
        shape = len(p) == 3 and len(p[0]) >= 17 and len(p[1]) >= 5 and len(p[2]) >= 20 and not re.search(r"[\s'\"]", tok)
        res.append(("ok" if shape else "INVALID", "DISCORD_BOT_TOKEN " + ("has a plausible shape" if shape else "does not look like a bot token (stray quotes/spaces or truncated?)")))
    sys.path.insert(0, str(ROOT))
    from ai.keys import parse_keys

    fks = parse_keys(v.get("FINNHUB_API_KEY"), v.get("FINNHUB_API_KEYS"))
    if fks:
        ok = all(re.fullmatch(r"[A-Za-z0-9]{20,64}", k) for k in fks)
        res.append(("ok" if ok else "INVALID", f"FINNHUB_API_KEY(S): {len(fks)} key(s), " + ("all have a plausible shape" if ok else "at least one contains unexpected characters")))
    names = [n for n in re.split(r"[,;\s]+", (v.get("AI_PROVIDERS") or "groq,gemini,openrouter").upper()) if n]
    for name in dict.fromkeys(names):  # AI provider chain: one plausibility line per provider that has a key
        oks = parse_keys(v.get(f"{name}_API_KEY"), v.get(f"{name}_API_KEYS"))
        if oks:
            ok = all(len(k) >= 20 and not re.search(r"[\s'\"]", k) for k in oks)
            res.append(("ok" if ok else "INVALID", f"{name}_API_KEY(S): {len(oks)} key(s), " + ("plausible" if ok else "at least one looks truncated or has stray quotes/spaces")))
    if v.get("GLOBAL_DIGEST_CHANNEL_ID"):
        res.append(("ok" if fks else "INVALID", "GLOBAL_DIGEST_CHANNEL_ID is set: " + ("a Finnhub key is present for the proxy quotes" if fks else "the digests need FINNHUB_API_KEY")))
    else:
        res.append(("ok", "global digests are off (GLOBAL_DIGEST_CHANNEL_ID empty)"))
    if not v.get("COMPETITION_END_DATE"):
        res.append(("ok", "COMPETITION_END_DATE is empty: AI prompts will say the time left is unknown (suggested: 2027-01-15)"))
    try:
        Config.load(v, use_dotenv=False)
        res.append(("ok", "the application's Config.load accepts this configuration"))
    except ConfigError as e:
        res.append(("INVALID", f"Config.load rejected it: {e}"))  # ConfigError messages never include values
    return res


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("source")
    ap.add_argument("--target", default=str(ROOT / ".env"))
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    src_path, target = Path(a.source), Path(a.target)
    if not src_path.is_file():
        print(f"Source file not found: {src_path}")
        return 2
    src = src_path.read_text(encoding="utf-8-sig")
    existing = target.read_text(encoding="utf-8-sig") if target.exists() else None
    text, rep = merge_env(existing, src)
    for label, names in (("Kept existing credentials (source had them empty)", rep["kept_existing_credentials"]),
                         ("Preserved unrelated variables", rep["preserved_unrelated"]),
                         ("Added", rep["added"]), ("Changed", rep["changed"])):
        print(f"{label}: {', '.join(names) if names else 'none'}")
    print(f"Unchanged: {len(rep['unchanged'])} variable(s)")
    results = validate(text)
    for level, msg in results:
        print(f"  [{level}] {msg}")
    bad = [r for r in results if r[0] != "ok"]
    if a.dry_run:
        print("Dry run: nothing written.")
        return 1 if bad else 0
    if existing is not None:
        backup = target.with_name(f".env.bak-{datetime.now():%Y%m%d-%H%M%S}")
        shutil.copy2(target, backup)
        os.chmod(backup, 0o600)
        print(f"Backed up the previous file to {backup.name}")
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    print(f"Wrote {target.name} ({len(text.splitlines())} lines)." + ("  PROBLEMS FOUND - see above." if bad else ""))
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
