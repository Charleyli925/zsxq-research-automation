from __future__ import annotations

import json
import os
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

import zsxq_pipeline.browser as browser_module
from zsxq_pipeline.browser import BrowserSession, BrowserSessionError, CftLaunchOptions


class FakePage:
    def __init__(self, *, body: str = "已登录 前沿信息收录") -> None:
        self.body = body
        self.closed = False
        self.visited: list[str] = []

    def goto(self, url: str, **_kwargs) -> None:
        self.visited.append(url)

    def locator(self, _selector: str):
        page = self

        class Locator:
            def inner_text(self, **_kwargs) -> str:
                return page.body

        return Locator()

    def title(self) -> str:
        return "知识星球"

    def close(self) -> None:
        self.closed = True


class FakeContext:
    def __init__(self, page: FakePage, *, fail_new_page: bool = False) -> None:
        self.page = page
        self.fail_new_page = fail_new_page

    def new_page(self) -> FakePage:
        if self.fail_new_page:
            raise RuntimeError("Target.createTarget timed out")
        return self.page


class FakeManager:
    def __init__(self, page: FakePage, *, fail_new_page: bool = False) -> None:
        self.page = page
        self.fail_new_page = fail_new_page
        self.exited = False
        self.chromium = self

    def __enter__(self):
        return self

    def __exit__(self, *_args) -> None:
        self.exited = True

    def connect_over_cdp(self, endpoint: str, *, timeout: int):
        assert endpoint == "http://127.0.0.1:9223"
        assert timeout == 45_000

        class Browser:
            contexts = [FakeContext(self.page, fail_new_page=self.fail_new_page)]

        return Browser()


class FakeHttpResponse:
    def __init__(self, payload: bytes) -> None:
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *_args) -> None:
        return None

    def read(self) -> bytes:
        return self.payload


def test_session_lends_one_page_and_disconnects_without_closing_the_browser():
    page = FakePage()
    manager = FakeManager(page)
    with BrowserSession("http://127.0.0.1:9223", playwright_factory=lambda: manager) as session:
        assert session.page is page
        result = session.doctor(start_url="https://wx.zsxq.com/group/fixture", group_name="前沿信息收录")
        assert result.ok is True
        assert result.code == "ok"

    assert page.closed is True
    assert manager.exited is True


def test_repeated_sessions_close_every_caller_owned_page():
    pages: list[FakePage] = []
    managers: list[FakeManager] = []

    def factory() -> FakeManager:
        page = FakePage()
        manager = FakeManager(page)
        pages.append(page)
        managers.append(manager)
        return manager

    for _ in range(25):
        with BrowserSession("http://127.0.0.1:9223", playwright_factory=factory) as session:
            assert session.page.closed is False

    assert len(pages) == 25
    assert all(page.closed for page in pages)
    assert all(manager.exited for manager in managers)


def test_doctor_reports_login_without_downloading_or_mutating_profile():
    page = FakePage(body="请扫码登录")
    manager = FakeManager(page)
    with BrowserSession("http://127.0.0.1:9223", playwright_factory=lambda: manager) as session:
        result = session.doctor(start_url="https://wx.zsxq.com/group/fixture")

    assert result.ok is False
    assert result.code == "need_reauth"
    assert page.visited == ["https://wx.zsxq.com/group/fixture"]


def test_session_retries_a_transient_page_creation_failure_with_a_fresh_transport():
    first_page = FakePage()
    second_page = FakePage()
    first = FakeManager(first_page, fail_new_page=True)
    second = FakeManager(second_page)
    managers = iter((first, second))

    with BrowserSession(
        "http://127.0.0.1:9223",
        playwright_factory=lambda: next(managers),
        retry_delay_seconds=0,
    ) as session:
        assert session.page is second_page

    assert first.exited is True
    assert second.exited is True
    assert second_page.closed is True


def test_session_rechecks_full_cft_readiness_before_connection_retry(tmp_path, monkeypatch):
    first = FakeManager(FakePage(), fail_new_page=True)
    second = FakeManager(FakePage())
    managers = iter((first, second))
    options = CftLaunchOptions(
        executable_path=tmp_path / "cft",
        user_data_dir=tmp_path / "profile",
    )
    assert options.startup_timeout_seconds == 25.0
    session = BrowserSession(
        "http://127.0.0.1:9223",
        cft_launch_options=options,
        playwright_factory=lambda: next(managers),
        retry_delay_seconds=0,
    )
    readiness_checks: list[bool] = []
    monkeypatch.setattr(session, "_ensure_cft_ready", lambda: readiness_checks.append(True))

    with session:
        pass

    assert readiness_checks == [True, True]


def test_session_failure_preserves_the_exact_error_and_retry_diagnostics():
    managers = iter(
        (
            FakeManager(FakePage(), fail_new_page=True),
            FakeManager(FakePage(), fail_new_page=True),
        )
    )
    with pytest.raises(BrowserSessionError) as captured:
        with BrowserSession(
            "http://127.0.0.1:9223",
            playwright_factory=lambda: next(managers),
            retry_delay_seconds=0,
        ):
            pass

    assert captured.value.code == "blocked_browser_cdp_unresponsive"
    assert "Target.createTarget timed out" in captured.value.detail
    assert "connect_attempts=2" in captured.value.detail
    assert "preconnect[observed=0,owned=0,closed=0,failed=0]" in captured.value.detail


def test_dedicated_target_compaction_closes_only_surplus_owned_pages(tmp_path, monkeypatch):
    options = CftLaunchOptions(
        executable_path=tmp_path / "cft",
        user_data_dir=tmp_path / "profile",
        start_url="https://wx.zsxq.com/tags/foreign",
    )
    session = BrowserSession("http://127.0.0.1:9223", cft_launch_options=options)
    targets = [
        {"id": "topic-1", "type": "page", "url": "https://wx.zsxq.com/group/a/topic/1"},
        {"id": "foreign", "type": "page", "url": options.start_url},
        {"id": "blank", "type": "page", "url": "about:blank"},
        {"id": "topic-2", "type": "page", "url": "https://wx.zsxq.com/group/a/topic/2"},
        {"id": "other", "type": "page", "url": "https://example.com/private-draft"},
        {"id": "worker", "type": "service_worker", "url": "https://wx.zsxq.com/sw.js"},
    ]
    closed: list[str] = []
    monkeypatch.setattr(session, "_http_json", lambda _url: targets)
    monkeypatch.setattr(session, "_http_put", lambda url: closed.append(url) or b"")

    result = session._compact_owned_targets(limit=2)

    assert result.observed_pages == 5
    assert result.owned_pages == 4
    assert result.closed_pages == 2
    assert all("other" not in url and "worker" not in url and "foreign" not in url for url in closed)
    assert {url.rsplit("/", 1)[-1] for url in closed} == {"blank", "topic-2"}


def test_keepalive_creation_uses_the_supported_cdp_put_endpoint(tmp_path, monkeypatch):
    options = CftLaunchOptions(
        executable_path=tmp_path / "cft",
        user_data_dir=tmp_path / "profile",
        start_url="https://wx.zsxq.com/group/fixture",
    )
    session = BrowserSession("http://127.0.0.1:9223", cft_launch_options=options)
    requested: list[str] = []
    monkeypatch.setattr(session, "_http_json", lambda _url: [])
    monkeypatch.setattr(session, "_http_put", lambda url: requested.append(url) or b"")

    session._ensure_keepalive_page()

    assert requested == ["http://127.0.0.1:9223/json/new?https%3A%2F%2Fwx.zsxq.com%2Fgroup%2Ffixture"]


def test_local_cdp_http_never_uses_ambient_system_proxy(monkeypatch):
    calls: list[tuple[object, float]] = []

    class DirectOpener:
        def open(self, request, *, timeout: float):
            calls.append((request, timeout))
            if isinstance(request, str):
                return FakeHttpResponse(json.dumps({"webSocketDebuggerUrl": "ws://direct"}).encode())
            return FakeHttpResponse(b"Target is closing")

    monkeypatch.setattr(browser_module, "_DIRECT_CDP_OPENER", DirectOpener())
    monkeypatch.setattr(
        browser_module.urllib.request,
        "urlopen",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("ambient urlopen must not be used")),
    )

    payload = BrowserSession._http_json("http://127.0.0.1:9223/json/version")
    closed = BrowserSession._http_put("http://127.0.0.1:9223/json/close/fixture")

    assert payload["webSocketDebuggerUrl"] == "ws://direct"
    assert closed == b"Target is closing"
    assert calls[0] == ("http://127.0.0.1:9223/json/version", 1.5)
    assert calls[1][0].method == "PUT"


def test_cft_startup_removes_only_a_confirmed_dead_singleton_owner(tmp_path):
    profile = tmp_path / "profile"
    profile.mkdir()
    dead_pid = 999_999_999
    (profile / "SingletonLock").symlink_to(f"host-{dead_pid}")
    (profile / "SingletonCookie").write_text("stale", encoding="utf-8")
    (profile / "SingletonSocket").write_text("stale", encoding="utf-8")

    assert BrowserSession._remove_confirmed_dead_singletons(profile) is True
    assert not any((profile / name).exists() or (profile / name).is_symlink() for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"))

    (profile / "SingletonLock").symlink_to(f"host-{os.getpid()}")
    assert BrowserSession._remove_confirmed_dead_singletons(profile) is False
    assert (profile / "SingletonLock").is_symlink()


def test_cft_startup_requires_an_executable_only_when_cdp_is_unavailable(tmp_path, monkeypatch):
    options = CftLaunchOptions(
        executable_path=tmp_path / "missing-cft",
        user_data_dir=tmp_path / "profile",
    )
    session = BrowserSession("http://127.0.0.1:9223", cft_launch_options=options)
    monkeypatch.setattr(session, "_cdp_ready", lambda: False)

    with pytest.raises(BrowserSessionError, match="blocked_browser_missing"):
        session._ensure_cft_ready()


def test_headed_cft_launches_as_a_background_macos_window(tmp_path, monkeypatch):
    executable = tmp_path / "Google Chrome for Testing.app" / "Contents" / "MacOS" / "Google Chrome for Testing"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"fixture")
    executable.chmod(0o755)
    options = CftLaunchOptions(
        executable_path=executable,
        user_data_dir=tmp_path / "profile",
        start_url="https://wx.zsxq.com/group/fixture",
        headless=False,
        background=True,
    )
    commands: list[list[str]] = []
    monkeypatch.setattr(browser_module.sys, "platform", "darwin")
    monkeypatch.setattr(browser_module.subprocess, "Popen", lambda command, **_kwargs: commands.append(command))

    BrowserSession("http://127.0.0.1:9223", cft_launch_options=options)._launch_cft()

    command = commands[0]
    assert command[:5] == ["/usr/bin/open", "-g", "-n", str(executable.parents[2]), "--args"]
    assert "--remote-debugging-port=9223" in command
    assert f"--user-data-dir={tmp_path / 'profile'}" in command
    assert "--headless=new" not in command
    assert "--no-startup-window" in command
    assert options.start_url not in command


def test_headless_cft_keeps_direct_background_only_launch(tmp_path, monkeypatch):
    executable = tmp_path / "Google Chrome for Testing.app" / "Contents" / "MacOS" / "Google Chrome for Testing"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"fixture")
    executable.chmod(0o755)
    options = CftLaunchOptions(executable_path=executable, user_data_dir=tmp_path / "profile", headless=True)
    commands: list[list[str]] = []
    monkeypatch.setattr(browser_module.sys, "platform", "darwin")
    monkeypatch.setattr(browser_module.subprocess, "Popen", lambda command, **_kwargs: commands.append(command))

    BrowserSession("http://127.0.0.1:9223", cft_launch_options=options)._launch_cft()

    assert commands[0][0] == str(executable)
    assert "--headless=new" in commands[0]


class BackgroundBrowser(FakeManager):
    """Simulate an operator opening a tab during a background connection."""

    def __init__(self, urls, *, timeout=False):
        super().__init__(FakePage())
        self.pages = [SimpleNamespace(url=url) for url in urls]
        self.contexts = [self]
        self.calls = []
        self.timeout = timeout
        self.detached = False

    def connect_over_cdp(self, *args, **kwargs):
        return self

    def new_browser_cdp_session(self):
        return self

    def detach(self):
        self.detached = True

    @contextmanager
    def expect_page(self, predicate, *, timeout):
        assert timeout == 45_000
        assert not predicate(SimpleNamespace(url="about:blank"))
        yield SimpleNamespace(value=self.page)
        assert predicate(self.page)
        if self.timeout:
            raise RuntimeError("page event timeout")

    def send(self, method, params=None):
        self.calls.append((method, params))
        if method == "Target.createTarget":
            assert params["background"] is True and params["focus"] is False
            self.page.url = params["url"]
            return {"targetId": "worker" if "#zsxq-" in self.page.url else "keepalive"}
        if method == "Target.getTargets":
            return {"targetInfos": [
                {"type": "page", "targetId": key} for key in ("keepalive", "worker", "restored", "other-tab")
            ]}
        if method == "Browser.getWindowForTarget":
            restored = params["targetId"] in ("restored", "other-tab")
            return {"windowId": 2 if restored else 1, "bounds": {"windowState": "normal" if restored else "minimized"}}
        assert method in ("Browser.setWindowBounds", "Target.closeTarget")
        return {}


def background_session(tmp_path, monkeypatch, browsers, *, cold=False):
    options = CftLaunchOptions(
        executable_path=tmp_path / "cft",
        user_data_dir=tmp_path / "profile",
        start_url="https://wx.zsxq.com/group/fixture",
        headless=False,
    )
    managers = iter(browsers)
    session = BrowserSession(
        "http://127.0.0.1:9223",
        cft_launch_options=options,
        playwright_factory=lambda: next(managers),
        retry_delay_seconds=0,
    )
    readiness = iter([False, True] if cold else [True, True])
    monkeypatch.setattr(session, "_cdp_ready", lambda: next(readiness))
    monkeypatch.setattr(session, "_launch_cft", lambda: None if cold else pytest.fail("unexpected launch"))
    monkeypatch.setattr(session, "_http_json", lambda _: [])
    monkeypatch.setattr(session, "_http_put", lambda url: pytest.fail(f"unexpected HTTP request: {url}"))
    return session


def test_background_cold_start_minimizes_new_and_restored_windows_once(tmp_path, monkeypatch):
    browser = BackgroundBrowser([])
    with background_session(tmp_path, monkeypatch, [browser], cold=True) as session:
        assert session.page is browser.page
    assert browser.calls[0] == ("Target.createTarget", {
        "background": True, "focus": False, "url": "https://wx.zsxq.com/group/fixture",
        "newWindow": True, "windowState": "minimized",
    })
    assert [params for method, params in browser.calls if method == "Browser.setWindowBounds"] == [
        {"windowId": 2, "bounds": {"windowState": "minimized"}}
    ]
    assert browser.page.closed and browser.detached


@pytest.mark.parametrize("matching", [True, False])
def test_existing_window_state_is_preserved_even_when_adding_keepalive(tmp_path, monkeypatch, matching):
    url = "https://wx.zsxq.com/group/fixture" if matching else "https://example.com/"
    browser = BackgroundBrowser([url])
    with background_session(tmp_path, monkeypatch, [browser]) as session:
        assert session.page.url.startswith("about:blank#zsxq-")
    assert len(browser.calls) == (1 if matching else 2)
    for method, params in browser.calls:
        assert method == "Target.createTarget"
        assert set(params) == {"url", "background", "focus"}


def test_background_retry_cleans_only_its_own_target_and_never_activates_a_tab(tmp_path, monkeypatch):
    first = BackgroundBrowser(["about:blank"], timeout=True)
    second = BackgroundBrowser(["about:blank"])
    with background_session(tmp_path, monkeypatch, [first, second]) as session:
        assert session.page is second.page
    assert first.calls[-1] == ("Target.closeTarget", {"targetId": "worker"})
    assert first.detached and second.detached and first.exited and second.exited
    assert all(method == "Target.createTarget" for method, _ in second.calls)
