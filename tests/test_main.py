"""Тесты main.py. Вместо keys.urfu.ru и teamproject.urfu.ru работает фейковый сервер, наружу запросы не уходят."""
import json
import socket
import sys
import threading
import time
import tracemalloc
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator

import pytest
import requests
import requests.adapters

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import main  # noqa: E402 (путь к модулю добавляется строкой выше)


class FakeApi(BaseHTTPRequestHandler):
    """Минимальная имитация Keycloak и API teampro. Поведение настраивается атрибутами класса."""

    protocol_version = "HTTP/1.1"  # keep-alive, иначе незакрытые соединения не заметить
    login_ok = True
    put_status = 200
    live = 0
    lock = threading.Lock()
    puts: list[tuple[str, Any]] = []

    def setup(self) -> None:
        super().setup()
        with FakeApi.lock:
            FakeApi.live += 1

    def finish(self) -> None:
        super().finish()
        with FakeApi.lock:
            FakeApi.live -= 1

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 (имя параметра задано базовым классом)
        pass

    def _send(self, body: str, status: int = 200, headers: dict[str, str] | None = None) -> None:
        raw = body.encode()
        self.send_response(status)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _body(self) -> bytes:
        return self.rfile.read(int(self.headers.get("Content-Length", 0)))

    def do_GET(self) -> None:
        p = self.path
        port = int(self.headers["Host"].rsplit(":", 1)[1])
        if "openid-connect/auth" in p:
            self._send(f'<form action="http://127.0.0.1:{port}/login"><input name="x" value="1"></form>')
        elif "periods" in p:
            self._send(json.dumps({"current": {"year": 2026, "term": 1}}))
        elif "catalog" in p:
            self._send(json.dumps({"items": [{"id": "p1", "title": "Проект"}]}))
        elif p.endswith("/iterations"):
            self._send(json.dumps([{"id": "now", "title": "Сейчас"}, {"id": "future", "title": "Потом"},
                                   {"id": "past", "title": "Было"}]))
        elif "/scores" in p:
            period = {"now": ("2000-01-01", "2999-01-01"), "future": ("2999-01-01", "2999-02-01"),
                      "past": ("2000-01-01", "2000-02-01")}[p.split("/")[-2]]
            self._send(json.dumps({
                "iteration": {"gradingPeriod": {"beginning": period[0], "ending": period[1]}},
                "thematicGroups": [{"students": [{"studentId": f"s{i}", "person": {"fullname": f"S{i}"}}
                                                 for i in range(3)]}],
            }))
        else:
            self._send("{}", 404)

    def do_POST(self) -> None:
        self._body()
        if self.path == "/login":
            if FakeApi.login_ok:
                self._send("", 302, {"Location": "https://teamproject.urfu.ru/#state=s&code=CODE"})
            else:  # Keycloak на неверный пароль снова отдаёт форму
                self._send("<form></form>")
        else:
            self._send(json.dumps({"access_token": "TOKEN"}))

    def do_PUT(self) -> None:
        FakeApi.puts.append((self.path, json.loads(self._body())))
        self._send("{}", FakeApi.put_status)


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch) -> Iterator[int]:
    FakeApi.login_ok, FakeApi.put_status, FakeApi.puts = True, 200, []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeApi)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    real_make = main.make_session

    def make_local() -> requests.Session:
        # все https://<host>/path уводим на локальный http-сервер, остальное работает как в main
        s = real_make()
        real_request = s.request

        def request(method: str, url: str, *a: Any, **k: Any) -> requests.Response:
            if url.startswith("https://"):
                url = f"http://127.0.0.1:{port}/" + url.split("/", 3)[3]
            return real_request(method, url, *a, **k)

        setattr(s, "request", request)  # noqa: B010 (mypy не даёт присвоить метод напрямую)
        return s

    monkeypatch.setattr(main, "make_session", make_local)
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    yield port
    srv.shutdown()
    srv.server_close()


CREDS = {"username": "u@example.com", "password": "p"}


def test_process_user_grades_only_current_iteration(api: int) -> None:
    assert main.process_user(CREDS) is True
    paths = [p for p, _ in FakeApi.puts]
    assert paths == ["/api/v2/iterations/now/grades/curator"] + [
        f"/api/v2/iterations/now/grades/students/s{i}" for i in range(3)]
    assert {body["score"] for _, body in FakeApi.puts} == {100}


def test_rejected_put_reports_failure(api: int) -> None:
    FakeApi.put_status = 403
    assert main.process_user(CREDS) is False


def test_bad_password_raises_and_is_not_retried(api: int, monkeypatch: pytest.MonkeyPatch) -> None:
    FakeApi.login_ok = False
    with pytest.raises(main.BadCredentialsError):
        main.process_user(CREDS)
    attempts: list[int] = []
    real = main.process_user

    def counting(c: dict[str, str]) -> bool:
        attempts.append(1)
        return real(c)

    monkeypatch.setattr(main, "process_user", counting)
    main.process_user_with_retries(CREDS)
    assert len(attempts) == 1


def test_no_socket_or_memory_growth_over_many_cycles(api: int) -> None:
    for _ in range(20):
        main.process_user(CREDS)
    tracemalloc.start()
    base = tracemalloc.take_snapshot()
    for _ in range(200):
        assert main.process_user(CREDS)
    grown = sum(s.size_diff for s in tracemalloc.take_snapshot().compare_to(base, "filename"))
    tracemalloc.stop()
    deadline = time.monotonic() + 5
    while FakeApi.live and time.monotonic() < deadline:
        time.sleep(0.05)
    assert FakeApi.live == 0, "сессии не закрыли соединения"
    assert grown < 1_000_000, f"рост памяти {grown} байт за 200 циклов"


def test_http_retry_on_connection_drop(monkeypatch: pytest.MonkeyPatch) -> None:
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen()
    hits = []

    def accept_and_drop() -> None:
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                return
            hits.append(1)
            c.close()  # обрыв до TLS-рукопожатия, как SSLEOFError у keys.urfu.ru

    threading.Thread(target=accept_and_drop, daemon=True).start()
    s = main.make_session()
    adapter = s.get_adapter("https://")
    assert isinstance(adapter, requests.adapters.HTTPAdapter)
    adapter.max_retries.backoff_factor = 0
    with pytest.raises(requests.RequestException):
        s.get(f"https://127.0.0.1:{srv.getsockname()[1]}/", timeout=5)
    srv.close()
    assert len(hits) == 6  # 1 + 5 повторов


def _run_with(monkeypatch: pytest.MonkeyPatch, results: list[Any]) -> tuple[int, list[float]]:
    calls: list[int] = []
    sleeps: list[float] = []

    def fake(_c: dict[str, str]) -> bool:
        calls.append(1)
        r = results[len(calls) - 1]
        if isinstance(r, Exception):
            raise r
        return bool(r)

    monkeypatch.setattr(main, "process_user", fake)
    monkeypatch.setattr(time, "sleep", sleeps.append)
    main.process_user_with_retries(CREDS)
    return len(calls), sleeps


def test_user_retry_success_first_try(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _run_with(monkeypatch, [True]) == (1, [])


def test_user_retry_recovers(monkeypatch: pytest.MonkeyPatch) -> None:
    n, sleeps = _run_with(monkeypatch, [False, RuntimeError("boom"), True])
    assert n == 3
    assert len(sleeps) == 2
    assert all(120 <= d <= 180 for d in sleeps)


def test_user_retry_gives_up(monkeypatch: pytest.MonkeyPatch) -> None:
    n, sleeps = _run_with(monkeypatch, [False] * 10)
    assert n == main.USER_RETRIES + 1
    assert len(sleeps) == main.USER_RETRIES


def test_run_once_processes_users_in_order(monkeypatch: pytest.MonkeyPatch) -> None:
    order: list[str] = []
    monkeypatch.setattr(main, "check_connection", lambda: True)
    monkeypatch.setattr(main, "process_user_with_retries", lambda c: order.append(c["username"]))
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    main.run_once([{"username": "a"}, {"username": "b"}, {"username": "c"}])
    assert order == ["a", "b", "c"]


def test_run_once_without_internet(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(main, "check_connection", lambda: False)
    monkeypatch.setattr(main, "process_user_with_retries", lambda _c: pytest.fail("не должно вызываться"))
    main.run_once([CREDS])


def test_main_single_pass_without_loop(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / "credentials.json").write_text(json.dumps([CREDS]), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main, "LOOP_FLAG", False)
    runs: list[Any] = []
    monkeypatch.setattr(main, "run_once", runs.append)
    monkeypatch.setattr(time, "sleep", lambda _s: pytest.fail("без LOOP_FLAG спать не должен"))
    main.main()
    assert runs == [[CREDS]]


def test_get_date_from_dict() -> None:
    assert main.get_date_from_dict({}, "beginning") == date.today()
    assert main.get_date_from_dict({"iteration": None}, "ending") == date.today()
    info = {"iteration": {"gradingPeriod": {"ending": "2026-01-02"}}}
    assert main.get_date_from_dict(info, "ending") == date(2026, 1, 2)


def test_get_env_int(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("X_TEST", "42")
    assert main.get_env_int("X_TEST", 1) == 42
    monkeypatch.setenv("X_TEST", "abc")
    assert main.get_env_int("X_TEST", 1) == 1
    monkeypatch.delenv("X_TEST")
    assert main.get_env_int("X_TEST", 7) == 7


def test_check_connection_handles_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a: Any, **_k: Any) -> None:
        raise requests.exceptions.ReadTimeout("slow")

    monkeypatch.setattr(requests, "get", boom)
    assert main.check_connection() is False
