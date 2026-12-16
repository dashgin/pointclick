"""pointclick: jev's compact indexed snapshot for the fast path, Playwright for everything else."""

import asyncio
import atexit
import functools
import inspect
import json
import os
import re
import shutil
import signal
import struct
import subprocess
import tempfile
import threading
import time
import urllib.request
from importlib.metadata import version
from pathlib import Path

from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from playwright.async_api import Error as PWError
from playwright.async_api import TimeoutError as PWTimeout
from playwright.async_api import async_playwright

SNAPSHOT = (Path(__file__).parent / "snapshot.js").read_text()
OPS = {"click": "CLICK", "fill": "TYPE", "select": "SELECT"}
VALUE_ROLES = {"textbox", "searchbox", "combobox", "spinbutton"}
FINGERPRINT = (
    "() => [location.href, document.title, document.body?.innerText.length,"
    " document.querySelectorAll('a,button,input,select,textarea,[role]').length].join('|')"
)
# Two animation frames, or 150 ms, whichever first.
SETTLE = (
    "() => new Promise(r => { let n = 0; const f = () => ++n >= 2 ? r() : requestAnimationFrame(f);"
    " requestAnimationFrame(f); setTimeout(r, 150); })"
)

# After an action: done once the DOM has been still for QUIET s and no request younger than YOUNG s is
# pending, or after CAP s. Older requests (long-polls, streams) don't hold it up.
QUIET, YOUNG, CAP = 0.15, 0.5, 2.0
# A promise that never settles would otherwise hold the tool lock, and every later call, forever.
EVAL_TIMEOUT = 120
IGNORED_REQUESTS = {"image", "media", "font"}
DESKTOP = {
    "viewport": {"width": 1280, "height": 800},
    "device_scale_factor": 1,
    "is_mobile": False,
    "has_touch": False,
    "color_scheme": "light",
}

INSTRUCTIONS = (
    "Two browsers. `own` (the default): pointclick's own Chrome, clean and private; logins made in it are kept "
    "between sessions. Use it for localhost, public sites, tests and screenshots. `yours`: the person's running "
    "Chrome over CDP, with their profile and every site they are signed in to. Use it only when a page needs them "
    "signed in and logging in yourself is not possible (2FA, SSO, a captcha), or they ask for it; you act as them, "
    "so read before you click anything that sends, buys or deletes. Pick with navigate(browser=...); the choice "
    "holds until you pick again."
)
mcp = MCPServer("pointclick", version=version("pointclick"), instructions=INSTRUCTIONS)
S = {
    "pw": None,
    "browser": None,
    "ctx": None,
    "page": None,
    "index": {},
    "console": [],
    "fp": None,
    "notes": [],
    "inflight": {},
    "device": DESKTOP,
    "headless": os.environ.get("HEADED") != "1",
    "mine": set(),
    # Target ids of the tabs pointclick opened in the person's browser (see TABS_DIR).
    "tabs": set(),
    # "own" or "yours"; None until the first call decides.
    "mode": None,
    # Event-loop time the last tool call ended; what the idle close is measured from.
    "used": 0.0,
    # Where an idle close left off (page and storage), for the next call to reopen.
    "resume": None,
    "watch": None,
}

# The browser closes after POINTCLICK_IDLE minutes (default 10, 0: never) without a tool call; in the person's
# browser only pointclick's tabs do. Playwright turns background throttling off, so a page left open keeps its
# videos and animations running at full speed for as long as the client keeps this process: hours of CPU for a
# session nobody is using. The next call reopens it on the same page with the same cookies and storage. A window
# show() opened stays.
IDLE = float(os.environ.get("POINTCLICK_IDLE") or 10) * 60


# Opt-in: POINTCLICK_STATE=<file> keeps cookies, localStorage and IndexedDB across restarts. Loaded when the
# browser starts, rewritten after every tool call and before close. Treat the file like a password.
STATE_FILE = Path(os.environ["POINTCLICK_STATE"]).expanduser() if os.environ.get("POINTCLICK_STATE") else None

# browser="yours" attaches to a browser that is already running, with its profile and logins, at POINTCLICK_CDP
# (default http://localhost:9222). pointclick works in tabs it opens and leaves the others alone. Set, it is also
# the first choice when that browser is up. BROWSER_PATH launches any Chromium build.
CDP_URL = os.environ.get("POINTCLICK_CDP") or None
BROWSER_PATH = os.environ.get("BROWSER_PATH") or None
# Chrome refuses remote debugging on its default profile, so the person's debugging Chrome has a folder of its own.
START_CHROME = (
    'open -na "Google Chrome" --args --remote-debugging-port={port} --user-data-dir="$HOME/.pointclick/chrome"'
    " (macOS; elsewhere: chrome --remote-debugging-port={port} --user-data-dir=<a folder>), sign in there, then retry"
)

# The tabs pointclick opens in the person's browser are listed by target id in a file per process, so they close
# when it exits without close() (its client went away, SIGTERM, SIGHUP), and after a kill nothing can catch, the
# next pointclick to attach closes the tabs of every one that died. Without it each ended session leaves a tab.
TABS_DIR = Path(os.environ.get("POINTCLICK_TABS") or "~/.pointclick/tabs").expanduser()
_tasks = set()

# Clients may send tool calls in parallel; one browser and one current page serve them in turn.
_lock = asyncio.Lock()


def _one_at_a_time(tool):
    @functools.wraps(tool)
    async def run(*args, **kwargs):
        async with _lock:
            S["notes"] = []
            try:
                return await tool(*args, **kwargs)
            except ToolError:
                raise
            except Exception as e:
                # Anything else reaches the client as a bare "Error executing tool", and the agent can fix nothing.
                raise ToolError(f"{type(e).__name__}: {e}") from e
            finally:
                await _save_state()
                S["used"] = asyncio.get_running_loop().time()

    # Python 3.13 strips docstring indentation and 3.12 doesn't; clients would pay for the spaces.
    run.__doc__ = inspect.cleandoc(tool.__doc__)
    return run


def _load_state():
    if not STATE_FILE or not STATE_FILE.exists():
        return None
    try:
        return json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        return None  # a broken file means a fresh session, not a dead tool


async def _save_state():
    if S["mode"] == "yours" or not STATE_FILE or not S["ctx"] or not (S["browser"] and S["browser"].is_connected()):
        return
    try:
        # bounded: an open dialog or file chooser can stall it, and a save must never hold the tool lock
        state = await asyncio.wait_for(S["ctx"].storage_state(indexed_db=True), 5)
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE_FILE.with_name(STATE_FILE.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(state, f)
        os.replace(tmp, STATE_FILE)
    except (PWError, OSError, asyncio.TimeoutError):
        pass


def _track(page):
    # Popups (OAuth, new tabs) become the current page.
    S["page"] = page
    S["mine"].add(page)
    page.on("popup", _track)
    if S["mode"] == "yours":
        task = asyncio.ensure_future(_remember(page))
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)
    page.on("console", lambda m: _log(f"[{m.type}] {m.text}"))
    page.on("pageerror", lambda e: _log(f"[pageerror] {e}"))
    page.on("request", _request_started)
    page.on("requestfinished", _request_done)
    page.on("requestfailed", _request_done)


async def _remember(page):
    try:
        cdp = await page.context.new_cdp_session(page)
        tid = (await cdp.send("Target.getTargetInfo"))["targetInfo"]["targetId"]
        await cdp.detach()
    except PWError:
        return
    S["tabs"].add(tid)
    _write_tabs()
    await _apply_scheme(page)  # popups come through here only


async def _apply_scheme(page):
    # A tab in the person's browser starts in their light or dark mode, not the one ``device`` says.
    try:
        await page.emulate_media(color_scheme=S["device"]["color_scheme"])
    except PWError:
        pass


def _tabs_file(pid=None):
    return TABS_DIR / f"{pid or os.getpid()}.json"


def _write_tabs():
    try:
        if S["tabs"]:
            TABS_DIR.mkdir(parents=True, exist_ok=True)
            _tabs_file().write_text(json.dumps({"cdp": _cdp_address(), "tabs": sorted(S["tabs"])}))
        else:
            _tabs_file().unlink(missing_ok=True)
    except OSError:
        pass


def _close_targets(cdp, tids):
    # Plain HTTP, no event loop: it also runs at exit and in a signal handler. A tab already gone answers 404.
    for tid in tids:
        try:
            urllib.request.urlopen(f"{cdp.rstrip('/')}/json/close/{tid}", timeout=1).close()
        except OSError:
            pass


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def _sweep():
    """Close the tabs of every pointclick that died without closing them."""
    for f in TABS_DIR.glob("*.json"):
        try:
            pid = int(f.stem)
        except ValueError:
            continue
        if pid == os.getpid() or _alive(pid):
            continue
        try:
            listed = json.loads(f.read_text())
            _close_targets(listed["cdp"], listed["tabs"])
        except (OSError, ValueError, KeyError, TypeError):
            pass
        f.unlink(missing_ok=True)


def _close_tabs_now():
    """At exit: close this process's tabs in the person's browser, whatever state the event loop is in."""
    if S["tabs"]:
        _close_targets(_cdp_address(), S["tabs"])
        S["tabs"] = set()
    _write_tabs()


def _on_signal(sig, _frame):
    _close_tabs_now()
    signal.signal(sig, signal.SIG_DFL)
    os.kill(os.getpid(), sig)


def _request_started(request):
    if request.resource_type not in IGNORED_REQUESTS:
        S["inflight"][request] = asyncio.get_running_loop().time()


def _request_done(request):
    S["inflight"].pop(request, None)


def _log(line):
    S["console"].append(line)
    del S["console"][:-300]


def _cdp_address():
    return CDP_URL or "http://localhost:9222"


def _cdp_port():
    return _cdp_address().rstrip("/").rsplit(":", 1)[-1]


async def _cdp_up():
    def probe():
        try:
            with urllib.request.urlopen(f"{_cdp_address().rstrip('/')}/json/version", timeout=0.5):
                return True
        except OSError:
            return False

    return await asyncio.to_thread(probe)


async def _choose(browser):
    """The browser this call uses: the one asked for, the one in use, or the person's if it is up and configured."""
    if browser not in ("", "own", "yours"):
        raise ToolError(f'browser is "own" or "yours", not {browser!r}')
    if browser:
        return browser
    if S["mode"]:
        return S["mode"]
    if CDP_URL:
        if await _cdp_up():
            return "yours"
        S["notes"].append(
            f"No browser is listening at {_cdp_address()}, so this is pointclick's own. For the person's: "
            + START_CHROME.format(port=_cdp_port())
        )
    return "own"


async def _use(browser):
    """Switch to ``browser`` when it is not the one in use: the other is put away, its session kept."""
    mode = await _choose(browser)
    if S["mode"] and mode != S["mode"]:
        await _detach()
        S["resume"] = None
    S["mode"] = mode


async def _detach():
    await _save_state()
    if S["browser"] and S["browser"].is_connected():
        if S["mode"] == "yours":
            # Disconnecting leaves the person's browser running; only the tabs pointclick opened close.
            await asyncio.gather(*_tasks, return_exceptions=True)
            for page in S["mine"]:
                try:
                    await page.close()
                except PWError:
                    pass
            S["tabs"] = set()
            _write_tabs()
        await S["browser"].close()
    S.update(browser=None, ctx=None, page=None, index={}, fp=None, inflight={}, mine=set(), device=DESKTOP)


async def _launch(pw):
    # Installed Chrome first; Playwright's bundled Chromium when it's missing.
    headless = S["headless"]
    if S["mode"] == "yours":
        await asyncio.to_thread(_sweep)
        try:
            # no_defaults: otherwise Playwright takes over every download in the person's browser, theirs included. The
            # files go to a temp folder under a GUID, and it deletes that folder on disconnect.
            return await pw.chromium.connect_over_cdp(_cdp_address(), no_defaults=True)
        except PWError as e:
            raise ToolError(
                f"The person's browser is not reachable at {_cdp_address()} ({str(e).splitlines()[0]}). Start it: "
                + START_CHROME.format(port=_cdp_port())
                + '. Or use browser="own".'
            ) from None
    if BROWSER_PATH:
        try:
            return await pw.chromium.launch(executable_path=BROWSER_PATH, headless=headless)
        except PWError as e:
            raise RuntimeError(f"No browser at BROWSER_PATH={BROWSER_PATH}: {str(e).splitlines()[0]}") from None
    channel = os.environ.get("BROWSER_CHANNEL", "chrome")
    if channel == "chromium":
        return await pw.chromium.launch(headless=headless)
    try:
        return await pw.chromium.launch(channel=channel, headless=headless)
    except PWError as e:
        try:
            return await pw.chromium.launch(headless=headless)
        except PWError as e2:
            raise RuntimeError(
                f"No browser. {channel!r}: {str(e).splitlines()[0]} Bundled Chromium: {str(e2).splitlines()[0]} "
                "Install Chrome, or run: playwright install chromium"
            ) from None


async def _new_context(state=None):
    if S["mode"] == "yours" and S["browser"].contexts:
        # The running browser's own profile: its cookies and logins, not a copy.
        S["ctx"] = S["browser"].contexts[0]
        return
    S["ctx"] = await S["browser"].new_context(**S["device"], storage_state=state or _load_state())


async def _page():
    if S["browser"] and not S["browser"].is_connected():
        # Someone closed the window.
        S.update(browser=None, ctx=None, page=None, index={}, fp=None, inflight={}, mine=set())
    if S["page"] and not S["page"].is_closed():
        return S["page"]
    if not S["pw"]:
        S["pw"] = await async_playwright().start()
    if not S["browser"]:
        if not S["mode"]:
            S["mode"] = await _choose("")
        S["browser"] = await _launch(S["pw"])
        resume, S["resume"] = S["resume"], None
        await _new_context(resume and resume["state"])
        _watch()
        if resume:
            await _reopen(resume)
    open_pages = [p for p in S["ctx"].pages if p in S["mine"] and not p.is_closed()]
    if open_pages:
        S["page"] = open_pages[-1]
        return S["page"]
    page = await S["ctx"].new_page()
    if S["mode"] == "yours":
        await _apply_scheme(page)
    _track(page)
    return page


def _watch():
    if IDLE and not S["watch"]:
        S["used"] = asyncio.get_running_loop().time()
        S["watch"] = asyncio.ensure_future(_idle())


async def _idle():
    """Put the browser away once IDLE seconds pass without a tool call."""
    loop = asyncio.get_running_loop()
    try:
        while S["browser"]:
            if not (S["headless"] or S["mode"] == "yours"):
                await asyncio.sleep(IDLE)  # a window show() opened stays: a person may be logging in there
                continue
            wait = S["used"] + IDLE - loop.time()
            if wait > 0 or _lock.locked():
                await asyncio.sleep(max(wait, 0.1))
                continue
            async with _lock:
                if S["browser"] and S["used"] + IDLE <= loop.time():
                    await _put_away()
    finally:
        if S["watch"] is asyncio.current_task():
            S["watch"] = None


async def _put_away():
    page = S["page"] if S["page"] and not S["page"].is_closed() else None
    resume = {"url": page.url if page else "", "session": None, "state": None}
    try:
        # bounded, like _save_state: an open dialog can stall both
        resume["session"] = await asyncio.wait_for(_session_storage(), 5)
        if S["mode"] != "yours" and S["browser"].is_connected():
            resume["state"] = await asyncio.wait_for(S["ctx"].storage_state(indexed_db=True), 5)
    except (PWError, asyncio.TimeoutError):
        pass
    device = S["device"]
    await _detach()
    S["resume"] = resume
    if S["mode"] != "yours":
        S["device"] = device


async def _reopen(resume):
    S["notes"].append(
        f"The browser was closed after {IDLE / 60:g} idle minutes and reopened on the same page. Cookies and "
        "storage are kept; unsaved form input and scroll position are not."
    )
    try:
        await _restore_session_storage(resume["session"])
        if resume["url"].startswith("http"):
            page = await _page()
            await page.goto(resume["url"], wait_until="domcontentloaded", timeout=30000)
    except PWError:
        pass  # the site may be gone since; the next call works on a blank page


def _device(spec, current):
    m = re.fullmatch(r"(?:(\d+)x(\d+)(?:@(\d+(?:\.\d+)?))?)? ?(mobile)? ?(dark|light)?", " ".join(spec.lower().split()))
    if not m or not any(m.groups()):
        raise ValueError(f'device looks like "440x956@3 mobile dark", not {spec!r}')
    w, h, scale, mobile, scheme = m.groups()
    device = {**current, "color_scheme": scheme or current["color_scheme"]}
    if w:
        scale = float(scale or 1)
        device.update(
            viewport={"width": int(w), "height": int(h)},
            device_scale_factor=int(scale) if scale.is_integer() else scale,
            is_mobile=bool(mobile),
            has_touch=bool(mobile),
        )
    elif mobile:
        device.update(is_mobile=True, has_touch=True)
    return device


async def _session_storage():
    # storage_state() leaves sessionStorage out, and some apps keep their login there.
    page = S["page"]
    if not page or page.is_closed() or not page.url.startswith("http"):
        return None
    try:
        return page.url, await page.evaluate("() => Object.entries(sessionStorage)")
    except PWError:
        return None


async def _restore_session_storage(saved):
    if not saved or not saved[1]:
        return
    url, items = saved
    page = await _page()
    await page.goto(url, wait_until="domcontentloaded", timeout=30000)
    await page.evaluate("items => { for (const [k, v] of items) sessionStorage.setItem(k, v); }", items)


async def _set_device(device):
    # Scale and touch are fixed per context, so a new one takes over the old one's cookies and storage.
    if device == S["device"]:
        return
    if S["mode"] == "yours":
        # The running browser's context stays, so only what a page can change: its size and colour scheme.
        if any(device[k] != S["device"][k] for k in ("device_scale_factor", "is_mobile", "has_touch")):
            raise ValueError('in browser "yours" only the size and dark/light change; scale and mobile need "own"')
        page = await _page()
        if device["viewport"] != S["device"]["viewport"]:
            await page.set_viewport_size(device["viewport"])
        await page.emulate_media(color_scheme=device["color_scheme"])
        S["device"] = device
        return
    S["device"] = device
    if not S["ctx"]:
        return
    state = await S["ctx"].storage_state(indexed_db=True)
    session = await _session_storage()
    await S["ctx"].close()
    S.update(page=None, index={}, fp=None, inflight={})
    await _new_context(state)
    await _restore_session_storage(session)


def _pixels(data):
    if data[:4] == b"\x89PNG":
        return struct.unpack(">II", data[16:24])
    i = 2
    while i + 9 < len(data):
        marker, length = data[i + 1], struct.unpack(">H", data[i + 2 : i + 4])[0]
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            h, w = struct.unpack(">HH", data[i + 5 : i + 9])
            return w, h
        i += 2 + length
    return 0, 0


async def _settle(page):
    try:
        await page.wait_for_load_state("domcontentloaded", timeout=5000)
        await page.evaluate(SETTLE)
    except (PWError, PWTimeout):
        pass


async def _frame_snapshot(frame, full):
    if frame != frame.page.main_frame:
        box = await (await frame.frame_element()).bounding_box()
        if not box or not box["width"] or not box["height"]:
            return None
        vp = frame.page.viewport_size or await frame.page.evaluate("() => ({height: innerHeight})")
        if not full and (box["y"] >= vp["height"] or box["y"] + box["height"] <= 0):
            return None
    return await frame.evaluate(SNAPSHOT, full)


async def _snapshot(full):
    page = await _page()
    for attempt in range(40):
        try:
            frames = []
            for frame in page.frames:
                if frame.is_detached():
                    continue
                try:
                    snap = await _frame_snapshot(frame, full)
                except PWError:
                    if frame == page.main_frame:
                        raise
                    continue
                if snap:
                    frames.append((frame, snap))
            if frames and frames[0][0] == page.main_frame:
                return page, frames
        except PWError:
            pass
        await asyncio.sleep(0.05)
    raise RuntimeError("Page never settled")


def _norm(label):
    return " ".join(label.split())


def _render(page, frames, full):
    S["index"] = {}
    main = frames[0][1]
    lines = [f"url: {main['url']}", f"title: {main['title']}"]
    n = 0
    for frame, snap in frames:
        if frame != page.main_frame:
            lines.append(f"-- frame {snap['url'][:80]} --")
        nodes = {}
        for a in snap["actions"]:
            if a["kind"] not in OPS:
                continue
            e = nodes.get(a["node"])
            if e is None:
                n += 1
                label = _norm(a["label"].split(" → ")[0])
                e = nodes[a["node"]] = {"i": str(n), "a": a, "label": label, "ops": [], "options": []}
                S["index"][e["i"]] = {"frame": frame, "node": a["node"], "label": label, "options": e["options"]}
            if OPS[a["kind"]] not in e["ops"]:
                e["ops"].append(OPS[a["kind"]])
            if a["kind"] == "select":
                e["options"].append((a["value"], _norm(a["label"].split(" → ", 1)[-1])))
        for e in nodes.values():
            a = e["a"]
            bits = [f"[{e['i']}]", a["role"], repr(e["label"][:120])]
            value = a.get("current_value") if a["kind"] == "select" else a.get("value")
            if value and a["role"] in VALUE_ROLES:
                bits.append(f"value={value[:80]!r}")
            bits += [k for k in ("checked", "selected", "expanded") if a.get(k) == "true"]
            bits.append(f"<{','.join(e['ops'])}>")
            lines.append(" ".join(bits))
            for k, (_, label) in enumerate(e["options"], 1):
                lines.append(f"    [{e['i']}:{k}] {label}")
        if snap.get("omitted_actions"):
            lines.append(f"({snap['omitted_actions']} more elements omitted)")
    scroll = main["scroll"]
    if not full and scroll["y"] + main["h"] < scroll["height"] - 2:
        lines.append(f"(more below: {scroll['height'] - scroll['y'] - main['h']}px; SCROLL_DOWN or observe(full=true))")
    text = (main.get("text") or "").strip()
    if text:
        lines += ["", "text:", text[: 4000 if full else 1500]]
    return "\n".join(lines)


async def _fingerprint(page):
    try:
        return await page.evaluate(FINGERPRINT)
    except PWError:
        return None


async def _observe(full=False):
    page, frames = await _snapshot(full)
    S["fp"] = await _fingerprint(page)
    return _render(page, frames, full)


async def _quiet(page):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + CAP
    last, changed = await _fingerprint(page), loop.time()
    while loop.time() < deadline:
        await asyncio.sleep(0.05)
        fp, now = await _fingerprint(page), loop.time()
        if fp != last:
            last, changed = fp, now
        elif now - changed >= QUIET and not any(now - t < YOUNG for t in S["inflight"].values()):
            return


async def _wait_for_change(page, limit=3.0):
    # Against the last observe, so a change that already landed returns at once.
    deadline = asyncio.get_running_loop().time() + limit
    while asyncio.get_running_loop().time() < deadline:
        if await _fingerprint(page) != S["fp"]:
            return
        await asyncio.sleep(0.1)


class Stale(Exception):
    pass


async def _resolve(target):
    """Index from the last observe ("3", or "3:2" for a select option), or any Playwright selector."""
    page = await _page()
    idx, _, opt = target.partition(":")
    if idx.isdigit() and (not opt or opt.isdigit()):
        entry = S["index"].get(idx)
        if not entry:
            raise Stale(f"No element [{idx}] in the last observe.")
        el = await _element(entry)
        if el is None:
            # Re-rendered (framework swapped the node). Only follow it when the label is unambiguous.
            await _observe()
            same = [k for k, v in S["index"].items() if v["label"] == entry["label"] and v["frame"] == entry["frame"]]
            if len(same) != 1:
                raise Stale(f"[{idx}] is gone from the page.")
            idx, entry = same[0], S["index"][same[0]]
            el = await _element(entry)
            if el is None:
                raise Stale(f"[{idx}] is gone from the page.")
            S["notes"].append(f"The element was re-rendered; used [{idx}] {entry['label']!r}.")
        option = entry["options"][int(opt) - 1][0] if opt else None
        return el, option
    return page.locator(target).first, None


async def _element(entry):
    handle = await entry["frame"].evaluate_handle(
        "id => { const e = window.__jevFast?.nodes.get(id); return e?.isConnected ? e : null; }", entry["node"]
    )
    return handle.as_element()


async def _run(coro):
    page = await _page()
    before = await _fingerprint(page)
    try:
        await coro
    except Stale as e:
        return f"Stale: {e} Fresh table:\n\n" + await _observe()
    except ValueError as e:
        return f"Error: {e}\n\n" + await _observe()
    except (PWError, PWTimeout) as e:
        if before is None or await _fingerprint(page) == before:
            return f"Failed: {str(e).splitlines()[0][:300]}\n\n" + await _observe()
        S["notes"].append(
            "The action timed out, but the page changed since. Check whether it took effect before retrying."
        )
    await _settle(page)
    await _quiet(page)
    table = await _observe()
    return "".join(f"Note: {n}\n" for n in S["notes"]) + ("\n" if S["notes"] else "") + table


@mcp.tool()
@_one_at_a_time
async def navigate(url: str, device: str = "", browser: str = "") -> str:
    """Open url and return the indexed element table.
    device: "WxH@scale mobile dark", e.g. "440x956@3 mobile" (touch); "dark"/"light" alone keeps the size.
      Keeps cookies, storage; closes tabs. browser: "own"|"yours"."""
    await _use(browser)
    if device:
        await _set_device(_device(device, S["device"]))
    page = await _page()
    await page.goto(url, wait_until="domcontentloaded", timeout=30000)
    await _settle(page)
    await _quiet(page)
    table = await _observe()
    return "".join(f"Note: {n}\n" for n in S["notes"]) + ("\n" if S["notes"] else "") + table


@mcp.tool()
@_one_at_a_time
async def observe(full: bool = False) -> str:
    """Indexed table of interactive elements (all frames) plus visible text, in view; full=true: whole page."""
    return await _observe(full)


@mcp.tool()
@_one_at_a_time
async def act(operation: str, target: str = "", text: str = "") -> str:
    """Do one thing, then return the fresh table.
    operation: CLICK | TYPE | SELECT | PRESS | HOVER | SCROLL_DOWN | SCROLL_UP | WAIT.
      Returns once settled (max 2s); still loading then: WAIT (returns on change, max 3s).
    target: index from the table ("3"; "3:2" picks a SELECT option), or a Playwright selector
      ("input[type=password]", "role=button[name='OK']") for anything not in the table.
    text: TYPE value, SELECT option label (instead of "3:2"), or PRESS key ("Enter")."""
    op = operation.upper().replace("TYPE_TEXT", "TYPE")
    page = await _page()

    async def do():
        if op in ("SCROLL_DOWN", "SCROLL_UP"):
            await page.mouse.wheel(0, 600 if op == "SCROLL_DOWN" else -600)
            return
        if op == "WAIT":
            await _wait_for_change(page)
            return
        if op == "PRESS" and not target:
            await page.keyboard.press(text)
            return
        if not target:
            raise ValueError(f"{op} needs a target.")
        el, option = await _resolve(target)
        if op == "CLICK":
            await el.click(timeout=5000, no_wait_after=True)
        elif op == "TYPE":
            await el.fill(text, timeout=5000)
        elif op == "SELECT" and option:
            await el.select_option(value=option, timeout=5000)
        elif op == "SELECT":
            await el.select_option(label=text, timeout=5000)
        elif op == "PRESS":
            await el.press(text, timeout=5000, no_wait_after=True)
        elif op == "HOVER":
            await el.hover(timeout=5000)
        else:
            raise ValueError(f"Unknown operation {operation!r}.")

    return await _run(do())


async def _set_files(el, paths):
    """Hand Chrome the paths, not the bytes. Playwright's set_input_files streams the files and refuses anything over
    50 MB on an attached browser ("yours"); Chrome on this machine reads paths from disk at any size."""
    files = [str(Path(p).expanduser().resolve()) for p in paths]
    page = await _page()
    mark = os.urandom(4).hex()
    await el.evaluate("(e, m) => e.setAttribute('data-pointclick-upload', m)", mark)
    s = await page.context.new_cdp_session(page)
    try:
        find = f"document.querySelector('[data-pointclick-upload=\"{mark}\"]')"
        found = await s.send("Runtime.evaluate", {"expression": find})
        if oid := found["result"].get("objectId"):
            await s.send("DOM.setFileInputFiles", {"objectId": oid, "files": files})
        else:  # the input is inside a frame: Playwright's own way
            await el.set_input_files(files, timeout=5000)
    finally:
        await el.evaluate("e => e.removeAttribute('data-pointclick-upload')")
        await s.detach()


@mcp.tool()
@_one_at_a_time
async def upload(target: str, paths: list[str]) -> str:
    """Set files on a file input (target), or on the picker the target button opens."""

    async def do():
        el, _ = await _resolve(target)
        if await el.evaluate("e => e.tagName === 'INPUT' && e.type === 'file'"):
            await _set_files(el, paths)
            return
        # A picker opened from script (a hidden input's click()) cancels at once unless the chooser is taken.
        page = await _page()
        async with page.expect_file_chooser(timeout=5000) as chooser:
            await el.click(timeout=5000, no_wait_after=True)
        await _set_files((await chooser.value).element, paths)

    return await _run(do())


@mcp.tool()
@_one_at_a_time
async def screenshot(full_page: bool = False, format: str = "", path: str = "") -> Image | str:
    """JPEG of the current page, or format="png".
    path: save there instead (PNG unless .jpg); returns path and pixel size."""
    page = await _page()
    jpeg_path = path.lower().endswith((".jpg", ".jpeg"))
    fmt = (format or ("jpeg" if not path or jpeg_path else "png")).lower().replace("jpg", "jpeg")
    if fmt not in ("png", "jpeg"):
        raise ValueError(f"format is png or jpeg, not {format!r}")
    quality = (90 if path else 70) if fmt == "jpeg" else None
    data = await page.screenshot(type=fmt, quality=quality, full_page=full_page)
    if not path:
        return Image(data=data, format=fmt)
    out = Path(path).expanduser().resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(data)
    w, h = _pixels(data)
    return f"{out} {w}x{h} {fmt}"


@mcp.tool()
@_one_at_a_time
async def evaluate(js: str, max_chars: int = 6000) -> str:
    """Run JS in the page: an expression, or a function like "() => document.title".
    Returns JSON, cut at max_chars (0: no limit)."""
    page = await _page()
    try:
        result = await asyncio.wait_for(page.evaluate(js), EVAL_TIMEOUT)
    except TimeoutError:
        return f"Timed out after {EVAL_TIMEOUT} s; the page may still be running it."
    out = json.dumps(result, ensure_ascii=False, default=str)
    if max_chars and len(out) > max_chars:
        return f"{out[:max_chars]}\n(cut at {max_chars} of {len(out)} chars; max_chars=0 returns all of it)"
    return out


@mcp.tool()
@_one_at_a_time
async def console(clear: bool = True) -> str:
    """Console messages and page errors since the last call."""
    lines = S["console"][-100:]
    if clear:
        S["console"].clear()
    return "\n".join(lines) or "(empty)"


@mcp.tool()
@_one_at_a_time
async def show(visible: bool = True) -> str:
    """Show the window so a person can log in; visible=false hides it. Keeps the session."""
    if S["mode"] == "yours":
        return "Note: this is the person's own browser; its window is already theirs.\n\n" + await _observe()
    if S["resume"]:
        await _page()  # back where the idle close left off, so the window opens there
    if S["browser"] and S["browser"].is_connected() and S["headless"] == (not visible):
        return await _observe()
    url = S["page"].url if S["page"] and not S["page"].is_closed() else ""
    state = session = None
    if S["browser"] and S["browser"].is_connected():
        state = await S["ctx"].storage_state(indexed_db=True)
        session = await _session_storage()
        await S["browser"].close()
    S.update(browser=None, ctx=None, page=None, index={}, fp=None, inflight={}, mine=set(), headless=not visible)
    if not S["pw"]:
        S["pw"] = await async_playwright().start()
    S["browser"] = await _launch(S["pw"])
    await _new_context(state)
    _watch()
    await _restore_session_storage(session)
    page = await _page()
    if url.startswith("http"):
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        await _settle(page)
        await _quiet(page)
    return await _observe()


@mcp.tool()
async def close() -> str:
    """Close the browser; the next call starts a new session."""
    await _save_state()  # no lock: close must never wait on a running call (the save is bounded)
    if S["watch"]:
        S["watch"].cancel()
    if S["browser"] and S["browser"].is_connected():
        if S["mode"] == "yours":
            # Disconnecting leaves the browser running; the tabs pointclick opened go with it.
            await asyncio.gather(*_tasks, return_exceptions=True)
            for page in S["mine"]:
                try:
                    await page.close()
                except PWError:
                    pass
            S["tabs"] = set()
            _write_tabs()
        await S["browser"].close()
    if S["pw"]:
        await S["pw"].stop()
    S.update(
        pw=None,
        browser=None,
        ctx=None,
        page=None,
        index={},
        console=[],
        fp=None,
        notes=[],
        inflight={},
        device=DESKTOP,
        headless=os.environ.get("HEADED") != "1",
        mine=set(),
        mode=None,
        resume=None,
        watch=None,
    )
    return "closed"


# On macOS, Chrome copies itself (~750 MB) into $TMPDIR/../X/<bundle id>.code_sign_clone/ at every launch and
# deletes the copy only on a clean quit. Each killed debug Chrome leaves one behind; 100+ of them filled a disk.
CLONES_DIR = Path(tempfile.gettempdir()).resolve().parent / "X"  # resolved: lsof reports /private/var/...
CLONE_MIN_AGE = 600  # a Chrome launching right now may not have opened its copy yet


def _open_paths():
    """Every file path any of this user's processes has open, or None when lsof can't say."""
    try:
        out = subprocess.run(["lsof", "-Fn", "-u", str(os.getuid())], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    if not out.stdout:
        return None
    return {line[1:] for line in out.stdout.splitlines() if line.startswith("n/")}


def _sweep_clones(root=CLONES_DIR, open_paths=_open_paths):
    """Delete Chrome's leftover self-copies that no running process uses. Returns the ones removed."""
    clones = [c for c in root.glob("*.code_sign_clone/code_sign_clone.*") if c.is_dir()]
    now = time.time()
    clones = [c for c in clones if now - c.stat().st_mtime > CLONE_MIN_AGE]
    if not clones:
        return []
    in_use = open_paths()
    if in_use is None:
        return []  # can't tell which copy a running Chrome needs: delete nothing
    removed = []
    for c in clones:
        prefix = f"{c}/"
        if any(p.startswith(prefix) for p in in_use):
            continue
        shutil.rmtree(c, ignore_errors=True)
        removed.append(c)
    return removed


def main():
    if CLONES_DIR.is_dir():
        threading.Thread(target=_sweep_clones, daemon=True).start()
    atexit.register(_close_tabs_now)
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, _on_signal)
    mcp.run()


if __name__ == "__main__":
    main()
