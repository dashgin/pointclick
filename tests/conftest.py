import asyncio
import functools
import http.server
import json
import shutil
import socket
import subprocess
import threading
import time
import urllib.request
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from playwright.async_api import Error as PWError
from playwright.async_api import async_playwright

from pointclick import server

PAGES = Path(__file__).parent / "pages"


class Quiet(http.server.SimpleHTTPRequestHandler):
    def do_GET(self):
        # /slow?ms=N answers after N ms.
        if self.path.startswith("/slow"):
            time.sleep(int(parse_qs(urlparse(self.path).query)["ms"][0]) / 1000)
            self.send_response(204)
            self.end_headers()
            return
        # /download/NAME?ms=N is an attachment whose second half comes after N ms.
        if self.path.startswith("/download/"):
            url = urlparse(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Disposition", f'attachment; filename="{Path(url.path).name}"')
            self.send_header("Content-Length", "8")
            self.end_headers()
            self.wfile.write(b"%PDF")
            self.wfile.flush()
            time.sleep(int(parse_qs(url.query).get("ms", ["0"])[0]) / 1000)
            self.wfile.write(b"-1.4")
            return
        super().do_GET()

    def log_message(self, *args):
        pass


def _serve(host):
    handler = functools.partial(Quiet, directory=str(PAGES))
    httpd = http.server.ThreadingHTTPServer((host, 0), handler)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


@pytest.fixture(scope="session")
def origins():
    # 127.0.0.1 and localhost are different sites, so the child iframe is a real out-of-process frame.
    a, b = _serve("127.0.0.1"), _serve("127.0.0.1")
    yield f"http://127.0.0.1:{a.server_port}", f"http://localhost:{b.server_port}"
    a.shutdown()
    b.shutdown()


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def browser():
    yield server
    await server.close()


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
async def running(tmp_path, monkeypatch):
    # A browser someone else started, with its own profile and a tab of its own; pointclick attaches over CDP.
    port = _free_port()
    async with async_playwright() as pw:
        args = [f"--remote-debugging-port={port}"]
        try:
            ctx = await pw.chromium.launch_persistent_context(tmp_path / "profile", channel="chrome", args=args)
        except PWError:
            ctx = await pw.chromium.launch_persistent_context(tmp_path / "profile", args=args)
        monkeypatch.setattr(server, "CDP_URL", f"http://127.0.0.1:{port}")
        monkeypatch.setattr(server, "TABS_DIR", tmp_path / "tabs")
        yield ctx
        await server.close()
        await ctx.close()


@pytest.fixture
async def chromium_build():
    # Any Chromium on disk that isn't reached through a channel: Playwright's own, or an installed Chrome.
    async with async_playwright() as pw:
        bundled = pw.chromium.executable_path
    for path in (
        bundled,
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        shutil.which("google-chrome"),
    ):
        if path and Path(path).exists():
            return path
    pytest.skip("no Chromium build on disk")


class Untouched:
    """A Chrome no Playwright started: ``running`` is launched by one, which moves the downloads itself."""

    def __init__(self, port, downloads):
        self.address, self.downloads = f"http://127.0.0.1:{port}", downloads

    def up(self):
        try:
            with urllib.request.urlopen(f"{self.address}/json/version", timeout=0.5):
                return True
        except OSError:
            return False

    def open(self, url):
        """What the person does: a tab of their own, opened by Chrome and not through pointclick."""
        req = urllib.request.Request(f"{self.address}/json/new?{url}", method="PUT")
        urllib.request.urlopen(req, timeout=5).close()


@pytest.fixture
async def untouched(tmp_path, monkeypatch, chromium_build):
    downloads, profile, port = tmp_path / "Downloads", tmp_path / "profile", _free_port()
    downloads.mkdir()
    (profile / "Default").mkdir(parents=True)
    prefs = {"download": {"default_directory": str(downloads), "prompt_for_download": False}}
    (profile / "Default" / "Preferences").write_text(json.dumps(prefs))
    args = ["--headless=new", "--no-sandbox", "--no-first-run", "--use-mock-keychain", "--password-store=basic"]
    args += ["--force-dark-mode", f"--remote-debugging-port={port}", f"--user-data-dir={profile}"]
    chrome = Untouched(port, downloads)
    proc = subprocess.Popen([chromium_build, *args], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(200):
            if chrome.up():
                break
            await asyncio.sleep(0.1)
        else:
            pytest.fail("Chrome did not open its debugging port")
        monkeypatch.setattr(server, "CDP_URL", chrome.address)
        monkeypatch.setattr(server, "TABS_DIR", tmp_path / "tabs")
        yield chrome
        await server.close()
    finally:
        proc.terminate()
        proc.wait()
