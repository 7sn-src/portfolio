"""Read-only scanner for the StockTrak web app (run on YOUR PC, in YOUR logged-in browser session).

What it does: loads a small, rate-limited set of pages reachable from the app's own navigation and records their STRUCTURE -
headings, tables (headers, row counts, format-preserving masked sample rows), filters/inputs (names, labels, never values),
buttons/links, export/download controls, pagination, and the app's own API calls (method, path, parameter NAMES, status,
content type, JSON key structure - never values, never request bodies, never headers or cookies).

What it never does: click buttons, submit forms, type into fields, follow logout/delete/trade/order links, download files,
read cookies/storage/tokens, or bypass login/MFA/CAPTCHA (log in yourself first: `python bot.py --stocktrak-login`).
Emails and long digit runs are always redacted; add your own names with --redact. Review the report before sharing it.
"""
from __future__ import annotations

import asyncio
import json
import re
import zipfile
from collections import Counter, deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qsl, urljoin, urlsplit

DENY_RX = re.compile(
    r"log\s*-?\s*out|sign\s*-?\s*out|delete|remove|cancel|close\s*-?\s*account|password|reset|unsubscribe|confirm|submit|"
    r"place\s*-?\s*order|new\s*-?\s*order|\b(buy|sell|short|cover)\b|execute|liquidate|withdraw|transfer|\bjoin\b|\bleave\b|register|"
    r"upgrade|checkout|payment|purchase|subscribe|invite|switch", re.I)
SKIP_EXT = {".pdf", ".zip", ".csv", ".xls", ".xlsx", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".js", ".css", ".ico", ".woff", ".woff2", ".mp4", ".doc", ".docx"}
EXPORT_RX = re.compile(r"export|download|excel|csv|xls|print|report", re.I)


# ------------------------------------------------------------------------------------------------- pure helpers
def template_path(path: str) -> str:
    p = re.sub(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", "{id}", path, flags=re.I)
    return re.sub(r"\d+", "{n}", p)


def page_key(url: str) -> str:
    sp = urlsplit(url)
    names = ",".join(sorted({k for k, _ in parse_qsl(sp.query, keep_blank_values=True)}))
    return f"{sp.netloc}{template_path(sp.path.rstrip('/') or '/')}" + (f"?{names}" if names else "")


def display_url(url: str) -> str:
    """host + path + parameter NAMES only (values can carry ids/tokens)."""
    sp = urlsplit(url)
    names = ",".join(sorted({k for k, _ in parse_qsl(sp.query, keep_blank_values=True)}))
    return f"{sp.netloc}{sp.path}" + (f"?{names}=…" if names else "")


def is_safe_navigation(url: str, text: str, allowed_hosts: set[str]) -> tuple[bool, str]:
    try:
        sp = urlsplit(url)
    except ValueError:
        return False, "unparseable URL"
    if sp.scheme not in ("http", "https"):
        return False, "not an http(s) link"
    if sp.netloc not in allowed_hosts:
        return False, "other site"
    if any(sp.path.lower().endswith(e) for e in SKIP_EXT):
        return False, "file/asset link (not opened)"
    if DENY_RX.search(sp.path) or DENY_RX.search(sp.query) or DENY_RX.search(text or ""):
        return False, "matches the do-not-follow list (logout/delete/trade/order/...)"
    return True, ""


def mask_cell(s: str, limit: int = 40) -> str:
    """Format-preserving mask: digits->9, lower->a, upper->A, everything else kept ('$1,405.10' -> '$9,999.99')."""
    out = []
    for ch in (s or "")[:limit]:
        out.append("9" if ch.isdigit() else "a" if ch.islower() else "A" if ch.isupper() else ch)
    return "".join(out)


_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+")
_LONGNUM = re.compile(r"\d{6,}")


def redact(s: str, names: tuple[str, ...] = ()) -> str:
    s = _LONGNUM.sub("<num>", _EMAIL.sub("<email>", s or ""))
    for n in names:
        if n:
            s = re.sub(re.escape(n), "<redacted>", s, flags=re.I)
    return s


def string_kind(s: str) -> str:
    t = s.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}([T ].*)?", t) or re.fullmatch(r"\d{1,2}/\d{1,2}/\d{2,4}(\s*-?\s*\d{1,2}:\d{2}.*)?", t):
        return "str(date-like)"
    if re.fullmatch(r"[-($]*\$?[\d,]+(\.\d+)?\)?", t) and any(c.isdigit() for c in t):
        return "str(money/number-like)"
    return "str"


def json_schema(obj, depth: int = 4):
    """Structure only: key names and value TYPES. String/number values are never kept."""
    if depth <= 0:
        return "…"
    if isinstance(obj, dict):
        return {k: json_schema(v, depth - 1) for k, v in list(obj.items())[:40]}
    if isinstance(obj, list):
        return {"_list_of": json_schema(obj[0], depth - 1) if obj else None, "_length": len(obj)}
    if isinstance(obj, bool):
        return "bool"
    if isinstance(obj, int):
        return "int"
    if isinstance(obj, float):
        return "float"
    if obj is None:
        return "null"
    return string_kind(obj) if isinstance(obj, str) else type(obj).__name__


EXTRACT_JS = r"""
() => {
  const txt = el => ((el.innerText || el.textContent || '') + '').replace(/\s+/g, ' ').trim().slice(0, 120);
  const vis = el => { const r = el.getBoundingClientRect(), s = getComputedStyle(el); return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const a = (el, n) => el.getAttribute(n) || '';
  const labelFor = el => { let t = a(el,'aria-label'); if (!t && el.id) { const l = document.querySelector('label[for="' + el.id + '"]'); if (l) t = txt(l); } if (!t) { const l = el.closest('label'); if (l) t = txt(l); } return t || a(el,'placeholder') || a(el,'title'); };
  const out = {title: document.title, url: location.href, headings: [], tables: [], grids: [], links: [], buttons: [], inputs: [], selects: [], forms: [], exports: [], pagination: [], hints: {}};
  document.querySelectorAll('h1,h2,h3').forEach(h => { if (out.headings.length < 20) out.headings.push(txt(h)); });
  document.querySelectorAll('table').forEach((t, i) => { if (i >= 8) return;
    let hdr = [...t.querySelectorAll('thead th')].map(txt); const rows = [...t.querySelectorAll('tbody tr')].length ? [...t.querySelectorAll('tbody tr')] : [...t.querySelectorAll('tr')].slice(1);
    if (!hdr.length) { const f = t.querySelector('tr'); if (f) hdr = [...f.children].map(txt); }
    out.tables.push({id: a(t,'id'), cls: a(t,'class').slice(0,60), caption: t.caption ? txt(t.caption) : '', visible: vis(t), headers: hdr, rowCount: rows.length,
                     sample: rows.slice(0, 3).map(r => [...r.children].map(txt))}); });
  document.querySelectorAll('[role=grid],[role=table],.ag-root,.MuiDataGrid-root,.dataTables_wrapper,[class*=datagrid],[class*=data-grid]').forEach((g, i) => { if (i >= 6) return;
    out.grids.push({role: a(g,'role'), cls: a(g,'class').slice(0,60), visible: vis(g), headers: [...g.querySelectorAll('[role=columnheader]')].map(txt).slice(0, 40), rows: g.querySelectorAll('[role=row]').length}); });
  document.querySelectorAll('a[href]').forEach((l, i) => { if (i >= 400) return;
    out.links.push({text: txt(l) || a(l,'aria-label') || a(l,'title'), href: l.href, visible: vis(l), nav: !!l.closest('nav,header,aside,[role=navigation],[class*=menu],[class*=sidebar]'), download: l.hasAttribute('download')}); });
  document.querySelectorAll('button,[role=button],input[type=button],input[type=submit],a.btn,[role=menuitem],[role=tab]').forEach((b, i) => { if (i >= 200) return;
    out.buttons.push({tag: b.tagName.toLowerCase(), role: a(b,'role'), text: txt(b) || a(b,'value'), aria: a(b,'aria-label'), title: a(b,'title'), id: a(b,'id'), cls: a(b,'class').slice(0,60),
                      type: a(b,'type'), visible: vis(b), disabled: b.disabled === true, popup: a(b,'aria-haspopup'), expanded: a(b,'aria-expanded'), inForm: !!b.closest('form')}); });
  document.querySelectorAll('input,textarea').forEach((x, i) => { if (i >= 80) return; if (x.type === 'hidden') return;
    out.inputs.push({type: x.type || 'text', name: a(x,'name'), id: a(x,'id'), label: labelFor(x), visible: vis(x), readonly: x.readOnly === true}); });
  document.querySelectorAll('select').forEach((s, i) => { if (i >= 30) return;
    out.selects.push({name: a(s,'name'), id: a(s,'id'), label: labelFor(s), count: s.options.length, options: [...s.options].slice(0, 15).map(o => txt(o))}); });
  document.querySelectorAll('form').forEach((f, i) => { if (i >= 15) return; out.forms.push({action: a(f,'action').split('?')[0], method: (a(f,'method') || 'get').toLowerCase(), fields: f.querySelectorAll('input,select,textarea').length}); });
  const rx = /export|download|excel|csv|xls|print|report/i;
  document.querySelectorAll('a,button,[role=button],[role=menuitem],li,span,div').forEach(e => { if (out.exports.length >= 40) return;
    const t = txt(e), m = (t.length < 60 ? t : '') + ' ' + a(e,'aria-label') + ' ' + a(e,'title') + ' ' + a(e,'id') + ' ' + a(e,'class');
    if (rx.test(m) && (e.tagName === 'A' || e.tagName === 'BUTTON' || a(e,'role') || t.length < 40)) out.exports.push({tag: e.tagName.toLowerCase(), role: a(e,'role'), text: t.slice(0, 60), aria: a(e,'aria-label'), title: a(e,'title'), id: a(e,'id'), cls: a(e,'class').slice(0,60),
      href: e.tagName === 'A' ? e.href : '', download: e.hasAttribute && e.hasAttribute('download'), visible: vis(e), inMenu: !!e.closest('[role=menu],.dropdown-menu,[class*=dropdown],[class*=menu]')}); });
  document.querySelectorAll('.pagination,[class*=pagination],[class*=pager],[aria-label*=agination]').forEach((p, i) => { if (i >= 5) return; out.pagination.push({cls: a(p,'class').slice(0,60), items: [...p.querySelectorAll('a,button,li')].map(txt).slice(0, 15)}); });
  out.hints = {spa_react: !!document.querySelector('[data-reactroot],#root'), spa_angular: !!(window.angular || document.querySelector('[ng-version],[ng-app]')), spa_vue: !!(window.Vue || document.querySelector('[data-v-app]')),
               jquery: !!window.jQuery, datatables: !!(window.jQuery && window.jQuery.fn && window.jQuery.fn.dataTable), iframes: document.querySelectorAll('iframe').length};
  return out;
}
"""


# ------------------------------------------------------------------------------------------------- network log
class NetworkLog:
    """The app's own XHR/fetch calls on its own host: method, path template, parameter names, status, content type, JSON structure."""

    def __init__(self, allowed_hosts: set[str]):
        self.allowed, self.endpoints, self.websockets, self.downloads = allowed_hosts, {}, set(), Counter()
        self.tasks: list[asyncio.Task] = []
        self.current = ""

    def attach(self, page) -> None:
        page.on("response", lambda r: self.tasks.append(asyncio.ensure_future(self._on_response(r))))
        page.on("websocket", lambda ws: self.websockets.add(display_url(ws.url)))

    async def _on_response(self, resp) -> None:
        try:
            req = resp.request
            sp = urlsplit(resp.url)
            if sp.netloc not in self.allowed:
                return
            disp = resp.headers.get("content-disposition", "")
            if "attachment" in disp.lower():
                self.downloads[(req.method, template_path(sp.path), re.sub(r"\d", "9", disp)[:80])] += 1
            if req.resource_type not in ("xhr", "fetch"):
                return
            names = tuple(sorted({k for k, _ in parse_qsl(sp.query, keep_blank_values=True)}))
            key = (req.method, template_path(sp.path), names)
            e = self.endpoints.setdefault(key, {"method": req.method, "path": template_path(sp.path), "params": list(names), "count": 0,
                                                "statuses": Counter(), "content_types": set(), "schema": None, "pages": set()})
            e["count"] += 1
            e["statuses"][resp.status] += 1
            ct = resp.headers.get("content-type", "").split(";")[0]
            e["content_types"].add(ct)
            e["pages"].add(self.current)
            if e["schema"] is None and resp.status == 200 and "json" in ct:
                body = await resp.body()
                if len(body) < 2_000_000:
                    e["schema"] = json_schema(json.loads(body))
        except Exception:  # noqa: BLE001  a response we cannot read must never break the scan
            return

    async def drain(self) -> None:
        if self.tasks:
            await asyncio.gather(*self.tasks, return_exceptions=True)
            self.tasks.clear()

    def as_list(self) -> list[dict]:
        return [{**{k: v for k, v in e.items() if k not in ("statuses", "content_types", "pages")}, "statuses": dict(e["statuses"]),
                 "content_types": sorted(e["content_types"]), "seen_on": sorted(e["pages"])} for e in self.endpoints.values()]


# ------------------------------------------------------------------------------------------------- scanning
@dataclass
class ScanOptions:
    start_urls: list[str] = field(default_factory=list)
    max_pages: int = 25
    max_depth: int = 2
    delay: float = 2.0
    redact_names: tuple[str, ...] = ()
    raw_samples: bool = False
    save_html: bool = False
    headed: bool = False
    timeout_ms: int = 45000


def summarize_page(data: dict, opts: ScanOptions, base_url: str, allowed: set[str]) -> tuple[dict, list[tuple[str, str]]]:
    """Reduce the raw DOM extraction to the report entry (masked/redacted) + candidate navigation links."""
    R = lambda s: redact(s, opts.redact_names)  # noqa: E731
    cell = (lambda s: R(s)[:40]) if opts.raw_samples else (lambda s: mask_cell(R(s)))
    links, nav = [], []
    seen = set()
    for l in data["links"]:
        href = urljoin(base_url, l["href"]).split("#")[0]
        ok, why = is_safe_navigation(href, l["text"], allowed)
        key = page_key(href)
        links.append({"text": R(l["text"])[:60], "to": display_url(href), "nav": l["nav"], "followable": ok, "why_not": why})
        if ok and key not in seen:
            seen.add(key)
            nav.append((href, "nav" if l["nav"] else "content"))
    rep = {
        "url": display_url(data["url"]), "title": R(data["title"]), "headings": [R(h) for h in data["headings"]],
        "tables": [{"id": t["id"], "class": t["cls"], "caption": R(t["caption"]), "visible": t["visible"], "headers": [R(h) for h in t["headers"]], "row_count": t["rowCount"],
                    "sample_rows": [[cell(c) for c in r] for r in t["sample"]]} for t in data["tables"]],
        "grids": [{**g, "headers": [R(h) for h in g["headers"]]} for g in data["grids"]],
        "export_controls": [{**e, "text": R(e["text"]), "href": display_url(e["href"]) if e["href"] else ""} for e in data["exports"]],
        "buttons": [{"text": R(b["text"]), "aria": R(b["aria"]), "id": b["id"], "role": b["role"] or b["tag"], "visible": b["visible"], "popup": b["popup"], "in_form": b["inForm"]} for b in data["buttons"]
                    if b["text"] or b["aria"] or b["id"]][:60],
        "inputs": [{k: (R(v) if isinstance(v, str) else v) for k, v in i.items()} for i in data["inputs"]],
        "selects": [{**s, "label": R(s["label"]), "options": [R(o) for o in s["options"]]} for s in data["selects"]],
        "forms": data["forms"], "pagination": [{"class": p["cls"], "items": [R(x) for x in p["items"]]} for p in data["pagination"]],
        "links": links[:120], "framework_hints": data["hints"],
    }
    return rep, nav


async def run_scan(cfg, opts: ScanOptions, out=print) -> dict:
    from playwright.async_api import async_playwright

    from stocktrak.browser import looks_like_login

    allowed = {urlsplit(u).netloc for u in opts.start_urls}
    report: dict = {"generated_at": datetime.now().isoformat(timespec="seconds"), "options": {"max_pages": opts.max_pages, "max_depth": opts.max_depth, "delay_s": opts.delay,
                    "raw_samples": opts.raw_samples, "start": [display_url(u) for u in opts.start_urls]}, "pages": [], "skipped": [], "stopped": None}
    net = NetworkLog(allowed)
    queue, seen, templates, skipped_seen = deque((u, 0) for u in opts.start_urls), set(), set(), set()
    async with async_playwright() as p:
        ctx = await p.chromium.launch_persistent_context(str(cfg.stocktrak_profile_dir), headless=not opts.headed)
        try:
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            net.attach(page)
            first = True
            while queue and len(report["pages"]) < opts.max_pages:
                url, depth = queue.popleft()
                key = page_key(url)
                if key in seen:
                    continue
                seen.add(key)
                ok, why = is_safe_navigation(url, "", allowed)
                if not ok:
                    report["skipped"].append({"url": display_url(url), "reason": why})
                    continue
                if not first:
                    await asyncio.sleep(opts.delay)
                first = False
                out(f"[{len(report['pages']) + 1}/{opts.max_pages}] {display_url(url)}")
                net.current = display_url(url)
                try:
                    await page.goto(url, wait_until="networkidle", timeout=opts.timeout_ms)
                    await page.wait_for_timeout(800)
                    html = await page.content()
                except Exception as e:  # noqa: BLE001
                    report["skipped"].append({"url": display_url(url), "reason": f"could not load ({type(e).__name__})"})
                    continue
                if looks_like_login(page.url, html):
                    report["stopped"] = ("A login page was reached: you are not logged in (or the session expired). Run `python bot.py --stocktrak-login`, "
                                         "log in, press Enter, then scan again.")
                    out(report["stopped"])
                    break
                await net.drain()
                data = await page.evaluate(EXTRACT_JS)
                rep, nav = summarize_page(data, opts, page.url, allowed)
                report["pages"].append(rep)
                for l in rep["links"]:  # links we deliberately did not open: listed so you can see what was avoided and why
                    if not l["followable"] and l["to"] not in skipped_seen:
                        skipped_seen.add(l["to"])
                        report["skipped"].append({"url": l["to"], "reason": l["why_not"]})
                if opts.save_html:
                    (Path(cfg.db_path).parent / "stocktrak_scan" / "html").mkdir(parents=True, exist_ok=True)
                    (Path(cfg.db_path).parent / "stocktrak_scan" / "html" / f"{len(report['pages']):02d}.html").write_text(html, encoding="utf-8")
                if depth < opts.max_depth:
                    for href, kind in nav:
                        tpl = page_key(href)
                        if tpl not in seen and tpl not in templates and (kind == "nav" or depth == 0):
                            templates.add(tpl)  # one page per URL template: /user/12 and /user/34 are the same page type
                            queue.append((href, depth + 1))
            await net.drain()
        finally:
            await ctx.close()
    report["network"] = net.as_list()
    report["websockets"] = sorted(net.websockets)
    report["download_responses"] = [{"method": k[0], "path": k[1], "content_disposition_pattern": k[2], "count": v} for k, v in net.downloads.items()]
    return report


# ------------------------------------------------------------------------------------------------- report files
def render_markdown(r: dict) -> str:
    L = ["# StockTrak site scan", f"Generated {r['generated_at']} | pages scanned: {len(r['pages'])} | skipped: {len(r['skipped'])}", ""]
    if r.get("stopped"):
        L += [f"**STOPPED:** {r['stopped']}", ""]
    L += ["## Pages", ""]
    for i, p in enumerate(r["pages"], 1):
        L += [f"### {i}. {p['url']}", f"Title: {p['title']}", "Headings: " + " | ".join(p["headings"][:8])]
        for t in p["tables"]:
            L.append(f"- **Table** ({t['row_count']} rows{'' if t['visible'] else ', hidden'}): headers = {t['headers']}")
            for row in t["sample_rows"][:2]:
                L.append(f"  - sample (masked): {row}")
        for g in p["grids"]:
            L.append(f"- **Grid** role={g['role']} rows={g['rows']} headers={g['headers']}")
        if p["export_controls"]:
            L.append("- **Export/download controls:**")
            for e in p["export_controls"][:12]:
                L.append(f"  - <{e['tag']}> text='{e['text']}' aria='{e['aria']}' id='{e['id']}' class='{e['cls']}' href='{e['href']}' download={e['download']} visible={e['visible']} in_menu={e['inMenu']}")
        if p["inputs"] or p["selects"]:
            L.append("- **Filters/inputs:** " + "; ".join([f"{i['type']} name='{i['name']}' label='{i['label']}'" for i in p["inputs"][:12]] +
                                                          [f"select '{s['label'] or s['name']}' options={s['options'][:6]}" for s in p["selects"][:8]]))
        if p["pagination"]:
            L.append(f"- **Pagination:** {p['pagination']}")
        vis_buttons = [b for b in p["buttons"] if b["visible"]][:15]
        if vis_buttons:
            L.append("- **Visible buttons:** " + ", ".join(f"'{b['text'] or b['aria']}'" for b in vis_buttons))
        L.append(f"- Framework hints: {p['framework_hints']}")
        navs = [l for l in p["links"] if l["nav"] and l["followable"]][:15]
        if navs:
            L.append("- **Navigation links:** " + ", ".join(f"'{l['text']}'->{l['to']}" for l in navs))
        L.append("")
    L += ["## The app's own API calls (structure only: no values, bodies, headers or cookies)", ""]
    for e in sorted(r.get("network", []), key=lambda x: x["path"]):
        L += [f"- `{e['method']} {e['path']}` params={e['params']} status={e['statuses']} type={e['content_types']} seen on {len(e['seen_on'])} page(s)",
              f"  - JSON structure: `{json.dumps(e['schema'])[:700]}`"]
    if r.get("websockets"):
        L += ["", f"WebSockets: {r['websockets']}"]
    if r.get("download_responses"):
        L += ["", f"Download responses seen: {r['download_responses']}"]
    L += ["", "## Pages not opened", ""] + [f"- {s['url']}: {s['reason']}" for s in r["skipped"][:60]]
    return "\n".join(L) + "\n"


def write_report(report: dict, outdir: Path) -> dict:
    outdir.mkdir(parents=True, exist_ok=True)
    md, js = outdir / "scan_report.md", outdir / "scan.json"
    md.write_text(render_markdown(report), encoding="utf-8")
    js.write_text(json.dumps(report, indent=1, default=list), encoding="utf-8")
    bundle = outdir / f"stocktrak_scan_{outdir.name}.zip"
    with zipfile.ZipFile(bundle, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(md, md.name)
        z.write(js, js.name)
    return {"markdown": md, "json": js, "zip": bundle}
