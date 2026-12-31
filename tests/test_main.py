"""Тесты main.py.

Вместо keys.urfu.ru и teamproject.urfu.ru работает фейковый сервер,
наружу запросы не уходят.
"""

import getpass
import io
import json
import logging
import socket
import sys
import threading
import time
import tracemalloc
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
import requests.adapters

import main

Result = main.Result
CREDS = {"username": "u@urfu.me", "password": "p"}
STUDENTS = [{"studentId": f"s{i}", "person": {"fullname": f"S{i}"}} for i in range(3)]
GRADED = ["/api/v2/iterations/now/grades/curator"] + [
    f"/api/v2/iterations/now/grades/students/s{i}" for i in range(3)
]


def scores(begin: str, end: str, students: list[Any] | None = None) -> object:
    """Ответ /iterations/{id}/scores: период оценивания и студенты."""
    return {
        "iteration": {"gradingPeriod": {"beginning": begin, "ending": end}},
        "thematicGroups": [{"students": STUDENTS if students is None else students}],
    }


def catalog_page(ids: list[str]) -> object:
    """Страница каталога, на которой проекты ids."""
    return {"items": [{"id": i, "title": f"Проект {i}"} for i in ids]}


class FakeApi(BaseHTTPRequestHandler):
    """Минимальная имитация Keycloak и API teampro.

    Поведение задают атрибуты класса, reset() возвращает умолчания.
    """

    # имена do_GET, do_POST, do_PUT требует BaseHTTPRequestHandler
    # pylint: disable=invalid-name

    # keep-alive, иначе незакрытые соединения не заметить
    protocol_version = "HTTP/1.1"
    lock = threading.Lock()
    live: ClassVar[int] = 0
    auth_page: ClassVar[str | None] = None
    # статус, Location и тело ответа на отправку формы входа
    login: ClassVar[tuple[int, str, str]] = (302, "", "")
    token: ClassVar[object] = None
    periods: ClassVar[object] = None
    catalog_pages: ClassVar[list[object]] = []
    iterations: ClassVar[object] = None
    scores: ClassVar[dict[str, object]] = {}
    put_status: ClassVar[int] = 200
    # подстрока пути -> HTTP-код ответа на GET
    get_status: ClassVar[dict[str, int]] = {}
    puts: ClassVar[list[tuple[str, Any]]] = []
    gets: ClassVar[list[str]] = []
    logins: ClassVar[int] = 0

    @classmethod
    def reset(cls) -> None:
        """Обычный портал: вход удаётся, один проект и три итерации."""
        cls.auth_page = None
        cls.login = (302, "https://teamproject.urfu.ru/#state=s&code=CODE", "")
        cls.token = {"access_token": "TOKEN"}
        cls.periods = {"current": {"year": 2026, "term": 1}}
        cls.catalog_pages = [catalog_page(["p1"])]
        cls.iterations = [
            {"id": "now", "title": "Сейчас"},
            {"id": "future", "title": "Потом"},
            {"id": "past", "title": "Было"},
        ]
        cls.scores = {
            "now": scores("2000-01-01", "2999-01-01"),
            "future": scores("2999-01-01", "2999-02-01"),
            "past": scores("2000-01-01", "2000-02-01"),
        }
        cls.put_status = 200
        cls.get_status = {}
        cls.puts = []
        cls.gets = []
        cls.logins = 0

    def setup(self) -> None:
        """Считает открытые соединения."""
        super().setup()
        with FakeApi.lock:
            FakeApi.live += 1

    def finish(self) -> None:
        """Считает закрытые соединения."""
        super().finish()
        with FakeApi.lock:
            FakeApi.live -= 1

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 (имя задано базовым классом)
        """Молчит, чтобы не засорять вывод тестов."""

    def _send(self, body: object, status: int = 200, location: str = "") -> None:
        raw = (body if isinstance(body, str) else json.dumps(body)).encode()
        self.send_response(status)
        if location:
            self.send_header("Location", location)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _get_body(self) -> object:
        url = urlsplit(self.path)
        path = url.path
        port = self.headers["Host"].rsplit(":", 1)[1]
        form = (
            f'<form action="http://127.0.0.1:{port}/login"><input name="x" value="1">'
        )
        if path.endswith("/openid-connect/auth"):
            return form if FakeApi.auth_page is None else FakeApi.auth_page
        if path.endswith("/catalog"):
            page = int(parse_qs(url.query)["page"][0])
            pages = FakeApi.catalog_pages
            return pages[page - 1] if page <= len(pages) else {"items": []}
        if path.endswith("/scores"):
            return FakeApi.scores[path.split("/")[-2]]
        if path.endswith("/iterations"):
            return FakeApi.iterations
        return FakeApi.periods

    def do_GET(self) -> None:
        """Отвечает на GET по пути запроса."""
        FakeApi.gets.append(self.path)
        status = next((s for p, s in FakeApi.get_status.items() if p in self.path), 200)
        self._send(self._get_body() if status == 200 else "{}", status)

    def do_POST(self) -> None:
        """Форма входа и обмен кода на токен."""
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if self.path == "/login":
            FakeApi.logins += 1
            status, location, body = FakeApi.login
            self._send(body, status, location)
        else:
            self._send(FakeApi.token)

    def do_PUT(self) -> None:
        """Записывает выставленную оценку."""
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeApi.puts.append((self.path, body))
        self._send("{}", FakeApi.put_status)


def closed_port() -> int:
    """Порт, на котором никто не слушает."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
    return port


@pytest.fixture(name="settings")
def fixture_settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[main.Settings]:
    """Запускает фейковый портал и отдаёт настройки, которые ведут на него."""
    FakeApi.reset()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeApi)
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    portal = main.Portal(
        realm_url=f"{base}/auth/realms/urfu-lk", api_url=f"{base}/api/v2", timeout=5
    )
    yield main.Settings(portal=portal, pacing=main.Pacing(connection_url=base))
    srv.shutdown()
    srv.server_close()


Configure = Callable[..., None]


@pytest.fixture(name="api")
def fixture_api(monkeypatch: pytest.MonkeyPatch) -> Configure:
    """Меняет поведение фейкового портала на время одного теста."""

    def configure(**attrs: object) -> None:
        for name, value in attrs.items():
            monkeypatch.setattr(FakeApi, name, value)

    return configure


def put_paths() -> list[str]:
    """Пути всех PUT-запросов к фейковому порталу."""
    return [p for p, _ in FakeApi.puts]


def test_grades_only_current_iteration(settings: main.Settings) -> None:
    """Оценки ставятся куратору и студентам только в открытой итерации."""
    assert main.process_user(CREDS, settings) is Result.OK
    assert put_paths() == GRADED
    assert {body["score"] for _, body in FakeApi.puts} == {100}


def test_scores_come_from_settings(settings: main.Settings) -> None:
    """Баллы куратору и студентам берутся из настроек."""
    custom = settings._replace(student_score=90, curator_score=80)
    assert main.process_user(CREDS, custom) is Result.OK
    assert [body["score"] for _, body in FakeApi.puts] == [80, 90, 90, 90]


def test_dry_run_changes_nothing(settings: main.Settings) -> None:
    """DRY_RUN проходит весь путь, но ничего не выставляет."""
    assert main.process_user(CREDS, settings._replace(dry_run=True)) is (Result.OK)
    assert not FakeApi.puts
    assert any("/scores" in p for p in FakeApi.gets)


@pytest.mark.parametrize(
    ("status", "expected", "logins"),
    [(403, Result.FAILED, 1), (401, Result.RETRY, 4), (500, Result.RETRY, 4)],
)
def test_rejected_put(
    settings: main.Settings, api: Configure, status: int, expected: Result, logins: int
) -> None:
    """4xx не повторяем, 401 (истёк токен) и 5xx повторяем, войдя заново."""
    api(put_status=status)
    assert main.process_user(CREDS, settings) is expected
    api(logins=0)
    assert main.process_user_with_retries(CREDS, settings) is False
    assert FakeApi.logins == logins


def test_bad_password_is_not_retried(
    settings: main.Settings, api: Configure, caplog: pytest.LogCaptureFixture
) -> None:
    """Keycloak снова показал форму: один вход, причина в логе."""
    page = '<form></form><span id="input-error">Неверный пароль.</span>'
    api(login=(200, "", page))
    assert main.process_user_with_retries(CREDS, settings) is False
    assert FakeApi.logins == 1
    assert "Неверный пароль." in caplog.text


@pytest.mark.parametrize(
    ("auth_page", "login", "token"),
    [
        ("<html>техработы</html>", None, None),
        ('<form><input name="x"></form>', None, None),
        (None, (302, "https://teamproject.urfu.ru/#error=x", ""), None),
        (None, (503, "", ""), None),
        (None, None, {"error": "invalid_grant"}),
        (None, None, "<html>не JSON</html>"),
    ],
)
def test_login_glitches_are_retried(
    settings: main.Settings,
    api: Configure,
    auth_page: str | None,
    login: tuple[int, str, str] | None,
    token: object,
) -> None:
    """Нет формы, нет кода, 5xx или нет токена: временный сбой."""
    api(auth_page=auth_page, login=login or FakeApi.login, token=token or FakeApi.token)
    assert main.process_user(CREDS, settings) is Result.RETRY
    assert not FakeApi.puts


def test_network_error_on_login_is_retried(settings: main.Settings) -> None:
    """Keycloak недоступен: временный сбой без трейсбэка."""
    portal = settings.portal._replace(
        realm_url=f"http://127.0.0.1:{closed_port()}/auth"
    )
    unreachable = settings._replace(portal=portal)
    assert main.process_user(CREDS, unreachable) is Result.RETRY


def test_no_current_period_is_permanent(
    settings: main.Settings, api: Configure
) -> None:
    """Без текущего периода оценивать нечего, повтор не поможет."""
    api(periods={"current": None})
    assert main.process_user(CREDS, settings) is Result.FAILED


@pytest.mark.parametrize(
    ("path", "status", "expected"),
    [
        ("periods", 500, Result.RETRY),
        ("periods", 403, Result.FAILED),
        ("catalog", 401, Result.RETRY),
        ("workspaces/p1/", 500, Result.RETRY),
        ("iterations/now/scores", 404, Result.FAILED),
    ],
)
def test_api_http_errors(
    settings: main.Settings, api: Configure, path: str, status: int, expected: Result
) -> None:
    """HTTP-ошибки API превращаются в итог без исключений."""
    api(get_status={path: status})
    assert main.process_user(CREDS, settings) is expected


@pytest.mark.parametrize(
    "broken",
    [
        {"periods": "<html>техработы</html>"},
        {"catalog_pages": [{"oops": 1}]},
        {"iterations": {"oops": 1}},
        {"scores": {"now": [], "future": [], "past": []}},
    ],
)
def test_unexpected_responses_are_retried(
    settings: main.Settings, api: Configure, broken: dict[str, object]
) -> None:
    """Ответ не того вида: временный сбой (бывают заглушки на время работ)."""
    api(**broken)
    assert main.process_user(CREDS, settings) is Result.RETRY
    assert not FakeApi.puts


def test_catalog_is_read_page_by_page(settings: main.Settings, api: Configure) -> None:
    """Проекты берутся по всем страницам каталога, не только по первой."""
    first = [f"a{i}" for i in range(9)]
    api(catalog_pages=[catalog_page(first), catalog_page(["b1", "b2"])])
    assert main.process_user(CREDS, settings) is Result.OK
    workspaces = [p.split("/")[4] for p in FakeApi.gets if "/workspaces/" in p]
    assert workspaces == [*first, "b1", "b2"]


def test_catalog_ignoring_page_does_not_loop(
    settings: main.Settings, api: Configure
) -> None:
    """Если API отдаёт одну и ту же страницу, читаем её один раз."""
    api(catalog_pages=[catalog_page([f"a{i}" for i in range(9)])] * 50)
    assert main.process_user(CREDS, settings) is Result.OK
    assert sum("/catalog" in p for p in FakeApi.gets) == 2
    assert sum("/workspaces/" in p for p in FakeApi.gets) == 9


def test_failed_project_does_not_stop_others(
    settings: main.Settings, api: Configure
) -> None:
    """Сбой в одном проекте не мешает оценить остальные."""
    api(catalog_pages=[catalog_page(["p1", "p2"])], get_status={"workspaces/p1/": 500})
    assert main.process_user(CREDS, settings) is Result.RETRY
    assert put_paths() == GRADED


def test_student_without_id(settings: main.Settings, api: Configure) -> None:
    """Студент без studentId пропускается, остальные получают оценку."""
    now = scores("2000-01-01", "2999-01-01", [{}, *STUDENTS])
    api(scores={**FakeApi.scores, "now": now})
    assert main.process_user(CREDS, settings) is Result.FAILED
    assert put_paths() == GRADED


def test_already_set_scores_are_not_sent_again(
    settings: main.Settings, api: Configure
) -> None:
    """Балл, который уже стоит, повторно не отправляется."""
    graded = scores("2000-01-01", "2999-01-01", [{**s, "score": 100} for s in STUDENTS])
    assert isinstance(graded, dict)
    graded["curator"] = {"score": 100}
    graded["thematicGroups"][0]["students"][1]["score"] = 90
    api(scores={**FakeApi.scores, "now": graded})
    assert main.process_user(CREDS, settings) is Result.OK
    assert put_paths() == [GRADED[2]]
    FakeApi.puts.clear()
    assert main.process_user(CREDS, settings._replace(curator_score=90)) is Result.OK
    assert put_paths() == [GRADED[0], GRADED[2]]


@pytest.mark.parametrize(
    ("opened", "dates", "graded"),
    [
        (False, ("2000-01-01", "2999-01-01"), False),
        (True, ("2000-01-01", "2000-02-01"), True),
        (None, ("2000-01-01", "2999-01-01"), True),
    ],
)
def test_portal_flag_beats_dates(
    settings: main.Settings,
    api: Configure,
    *,
    opened: bool | None,
    dates: tuple[str, str],
    graded: bool,
) -> None:
    """isGradingOpened от портала важнее дат; без флага сверяем даты."""
    now = scores(*dates)
    assert isinstance(now, dict)
    if opened is not None:
        now["iteration"]["isGradingOpened"] = opened
    api(scores={**FakeApi.scores, "now": now})
    assert main.process_user(CREDS, settings) is Result.OK
    assert put_paths() == (GRADED if graded else [])


def test_iteration_without_groups_grades_curator(
    settings: main.Settings, api: Configure
) -> None:
    """Итерация без тематических групп: оценка только куратору."""
    period = {"gradingPeriod": {"beginning": "2000-01-01", "ending": "2999-01-01"}}
    api(scores={**FakeApi.scores, "now": {"iteration": period}})
    assert main.process_user(CREDS, settings) is Result.OK
    assert put_paths() == GRADED[:1]


def test_put_network_error_is_retried(settings: main.Settings) -> None:
    """Портал оборвал соединение при выставлении оценки: временный сбой."""
    portal = settings.portal._replace(api_url=f"http://127.0.0.1:{closed_port()}")
    with main.make_session() as session:
        grader = main.Grader(session, "T", settings._replace(portal=portal))
        assert grader.put_score("x", 1) is Result.RETRY
        with pytest.raises(main.ApiError) as err:
            grader.get("x")
    assert err.value.result is Result.RETRY


def test_no_socket_or_memory_growth_over_many_cycles(settings: main.Settings) -> None:
    """Процесс живёт неделями: сессии закрываются, память не растёт."""
    for _ in range(20):
        main.process_user(CREDS, settings)
    tracemalloc.start()
    base = tracemalloc.take_snapshot()
    for _ in range(200):
        assert main.process_user(CREDS, settings) is Result.OK
    snapshot = tracemalloc.take_snapshot().compare_to(base, "filename")
    grown = sum(s.size_diff for s in snapshot)
    tracemalloc.stop()
    deadline = time.monotonic() + 5
    while FakeApi.live and time.monotonic() < deadline:
        threading.Event().wait(0.05)
    assert FakeApi.live == 0, "сессии не закрыли соединения"
    assert grown < 1_000_000, f"рост памяти {grown} байт за 200 циклов"


def test_http_retry_on_connection_drop() -> None:
    """Обрыв до TLS-рукопожатия (SSLEOFError на keys.urfu.ru) повторяется 5 раз."""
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
            c.close()

    threading.Thread(target=accept_and_drop, daemon=True).start()
    url = f"https://127.0.0.1:{srv.getsockname()[1]}/"
    s = main.make_session()
    adapter = s.get_adapter("https://")
    assert isinstance(adapter, requests.adapters.HTTPAdapter)
    adapter.max_retries.backoff_factor = 0
    with pytest.raises(requests.RequestException):
        s.get(url, timeout=5)
    srv.close()
    assert len(hits) == 6


def run_with(
    monkeypatch: pytest.MonkeyPatch, results: list[Result | Exception]
) -> tuple[int, list[float], bool]:
    """Гоняет process_user_with_retries на заданной череде итогов."""
    calls: list[int] = []
    sleeps: list[float] = []

    def fake(_c: dict[str, str], _s: main.Settings) -> Result:
        calls.append(1)
        r = results[len(calls) - 1]
        if isinstance(r, Exception):
            raise r
        return r

    monkeypatch.setattr(main, "process_user", fake)
    monkeypatch.setattr(time, "sleep", sleeps.append)
    ok = main.process_user_with_retries(CREDS, main.Settings())
    return len(calls), sleeps, ok


def test_user_retry_success_first_try(monkeypatch: pytest.MonkeyPatch) -> None:
    """Удача на первой попытке: без пауз."""
    assert run_with(monkeypatch, [Result.OK]) == (1, [], True)


def test_user_retry_recovers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Временный сбой и неожиданная ошибка повторяются через 2-3 минуты."""
    n, sleeps, ok = run_with(monkeypatch, [Result.RETRY, TypeError("boom"), Result.OK])
    assert (n, ok) == (3, True)
    assert len(sleeps) == 2
    assert all(120 <= d <= 180 for d in sleeps)


def test_user_retry_gives_up(monkeypatch: pytest.MonkeyPatch) -> None:
    """После всех повторов переходим к следующему пользователю."""
    n, sleeps, ok = run_with(monkeypatch, [Result.RETRY] * 10)
    assert (n, len(sleeps), ok) == (4, 3, False)


def test_permanent_failure_is_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    """Постоянная ошибка сразу завершает пользователя."""
    assert run_with(monkeypatch, [Result.FAILED]) == (1, [], False)


def test_run_once_processes_users_in_order(monkeypatch: pytest.MonkeyPatch) -> None:
    """Пользователи по порядку, пауза только между ними."""
    order: list[str] = []
    sleeps: list[float] = []

    def fake(c: dict[str, str], _s: main.Settings) -> bool:
        order.append(c["username"])
        return c["username"] != "b"

    monkeypatch.setattr(main, "check_connection", lambda _url: True)
    monkeypatch.setattr(main, "process_user_with_retries", fake)
    monkeypatch.setattr(time, "sleep", sleeps.append)
    users = [{"username": u, "password": "x"} for u in "abc"]
    assert main.run_once(users, main.Settings()) is False
    assert order == ["a", "b", "c"]
    assert len(sleeps) == 2
    assert all(5 <= d <= 30 for d in sleeps)


def test_run_once_without_internet(monkeypatch: pytest.MonkeyPatch) -> None:
    """Интернета нет пять проверок подряд: проход пропускается."""
    sleeps: list[float] = []
    monkeypatch.setattr(main, "check_connection", lambda _url: False)
    monkeypatch.setattr(
        main,
        "process_user_with_retries",
        lambda *_a: pytest.fail("не должно вызываться"),
    )
    monkeypatch.setattr(time, "sleep", sleeps.append)
    assert main.run_once([CREDS], main.Settings()) is False
    assert sleeps == [60] * 4


def test_wait_for_connection_recovers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Короткий обрыв интернета пережидаем."""
    answers = iter([False, True])
    monkeypatch.setattr(main, "check_connection", lambda _url: next(answers))
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    assert main.wait_for_connection(main.Pacing()) is True


def test_check_connection(settings: main.Settings) -> None:
    """Любой HTTP-ответ значит, что сеть есть; отказ соединения значит, что нет."""
    assert main.check_connection(settings.pacing.connection_url) is True
    assert main.check_connection(f"http://127.0.0.1:{closed_port()}") is False


@pytest.fixture(name="workdir")
def fixture_workdir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Пустая рабочая папка без переменных окружения скрипта и без терминала."""
    for name in ("LOOP_FLAG", "DRY_RUN", "URFU_USERNAME", "URFU_PASSWORD", "LOG_LEVEL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    return tmp_path


@pytest.mark.parametrize(("ok", "code"), [(True, 0), (False, 1)])
def test_main_single_pass(
    monkeypatch: pytest.MonkeyPatch, workdir: Path, *, ok: bool, code: int
) -> None:
    """Без LOOP_FLAG один проход; код возврата говорит, всё ли выставлено."""
    (workdir / "credentials.json").write_text(json.dumps([CREDS]), encoding="utf-8")
    runs: list[list[dict[str, str]]] = []

    def fake_run(users: list[dict[str, str]], _s: main.Settings) -> bool:
        runs.append(users)
        return ok

    monkeypatch.setattr(main, "run_once", fake_run)
    monkeypatch.setattr(time, "sleep", lambda _s: pytest.fail("спать не должен"))
    assert main.main() == code
    assert runs == [[CREDS]]


class StopLoopError(Exception):
    """Прерывает бесконечный цикл main в тесте."""


def test_main_loop(monkeypatch: pytest.MonkeyPatch, workdir: Path) -> None:
    """При LOOP_FLAG проходы повторяются через 5-6 часов."""
    monkeypatch.setenv("LOOP_FLAG", "true")
    monkeypatch.setenv("DRY_RUN", "1")
    monkeypatch.setenv("URFU_USERNAME", "env@urfu.me")
    monkeypatch.setenv("URFU_PASSWORD", "pw")
    runs: list[main.Settings] = []
    sleeps: list[float] = []

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) == 2:
            raise StopLoopError

    def fake_run(users: list[dict[str, str]], settings: main.Settings) -> bool:
        assert users == [{"username": "env@urfu.me", "password": "pw"}]
        runs.append(settings)
        return True

    monkeypatch.setattr(main, "run_once", fake_run)
    monkeypatch.setattr(time, "sleep", fake_sleep)
    with pytest.raises(StopLoopError):
        main.main()
    assert len(runs) == 2
    assert runs[0].loop
    assert runs[0].dry_run
    assert all(5 * 3600 <= d <= 6 * 3600 for d in sleeps)
    assert not (workdir / "credentials.json").exists()


def test_main_without_users(monkeypatch: pytest.MonkeyPatch, workdir: Path) -> None:
    """Учётных записей нет: код 1 и без попыток входа."""
    assert not any(workdir.iterdir())
    monkeypatch.setattr(
        main, "run_once", lambda *_a: pytest.fail("не должно вызываться")
    )
    assert main.main() == 1


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (json.dumps([CREDS]), [CREDS]),
        (json.dumps([{"username": " u@urfu.me ", "password": "p"}]), [CREDS]),
        (
            json.dumps([{"username": "user1@example.com", "password": "x"}, CREDS]),
            [CREDS],
        ),
        (
            json.dumps([{"username": "u@urfu.me"}, {"password": "p"}, "x", CREDS]),
            [CREDS],
        ),
        (json.dumps([{"username": "u@urfu.me", "password": ""}]), []),
        (json.dumps(CREDS), []),
        ("{не json", []),
    ],
)
def test_load_users_from_file(
    workdir: Path, content: str, expected: list[dict[str, str]]
) -> None:
    """Плохие и шаблонные записи пропускаются, хорошие остаются."""
    path = workdir / "credentials.json"
    path.write_text(content, encoding="utf-8")
    assert main.load_users(path) == expected


def test_load_users_file_is_directory(workdir: Path) -> None:
    """Bind mount отсутствующего файла создаёт папку: это не падение."""
    (workdir / "credentials.json").mkdir()
    assert not main.load_users(workdir / "credentials.json")


def test_load_users_env_wins(monkeypatch: pytest.MonkeyPatch, workdir: Path) -> None:
    """URFU_USERNAME и URFU_PASSWORD важнее credentials.json."""
    (workdir / "credentials.json").write_text(json.dumps([CREDS]), encoding="utf-8")
    monkeypatch.setenv("URFU_USERNAME", " env@urfu.me ")
    monkeypatch.setenv("URFU_PASSWORD", "pw")
    users = main.load_users(workdir / "credentials.json")
    assert users == [{"username": "env@urfu.me", "password": "pw"}]


class FakeTty(io.StringIO):
    """stdin, который выдаёт себя за терминал."""

    def isatty(self) -> bool:
        """Терминал."""
        return True


@pytest.mark.parametrize(
    ("answers", "expected"),
    [
        (["u@urfu.me ", "p"], [CREDS]),
        (["", "p"], []),
        ([EOFError()], []),
    ],
)
def test_load_users_asks_in_terminal(
    monkeypatch: pytest.MonkeyPatch,
    workdir: Path,
    answers: list[str | Exception],
    expected: list[dict[str, str]],
) -> None:
    """Без файла и переменных логин и пароль спрашиваются в терминале."""
    replies = iter(answers)

    def reply(_prompt: str = "") -> str:
        answer = next(replies)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(sys, "stdin", FakeTty())
    monkeypatch.setattr("builtins.input", reply)
    monkeypatch.setattr(getpass, "getpass", reply)
    assert main.load_users(workdir / "credentials.json") == expected


def test_get_date_from_dict() -> None:
    """Даты периода: обычные, включающие время, битые и отсутствующие."""
    today = main.urfu_today()
    assert main.get_date_from_dict({}, "beginning") == today
    assert main.get_date_from_dict({"iteration": None}, "ending") == today
    assert main.get_date_from_dict({"iteration": {"gradingPeriod": None}}, "x") == today

    def period(value: object) -> dict[str, Any]:
        return {"iteration": {"gradingPeriod": {"ending": value}}}

    assert main.get_date_from_dict(period("2026-01-02"), "ending") == date(2026, 1, 2)
    expected = date(2026, 1, 2)
    assert main.get_date_from_dict(period("2026-01-02T10:00:00Z"), "ending") == expected
    assert main.get_date_from_dict(period("скоро"), "ending") == today


def test_urfu_today_is_yekaterinburg_date(monkeypatch: pytest.MonkeyPatch) -> None:
    """Когда в UTC 20:00 1 января, в Екатеринбурге уже 2 января."""

    class FakeDatetime(datetime):
        """datetime, для которого сейчас 2026-01-01 20:00 UTC."""

        @classmethod
        def now(cls, tz: Any = None) -> "FakeDatetime":
            """Фиксированное время."""
            return cls.fromtimestamp(1_767_297_600, tz or UTC)

    monkeypatch.setattr(main, "datetime", FakeDatetime)
    assert main.urfu_today() == date(2026, 1, 2)
    utc_date = FakeDatetime.now(UTC).date()
    assert utc_date == date(2026, 1, 1)
    assert timedelta(hours=5) == timezone(timedelta(hours=5)).utcoffset(None)


def test_get_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Числа и флаги из переменных окружения."""
    monkeypatch.setenv("X_TEST", "42")
    assert main.get_env_int("X_TEST", 1) == 42
    monkeypatch.setenv("X_TEST", "abc")
    assert main.get_env_int("X_TEST", 1) == 1
    monkeypatch.delenv("X_TEST")
    assert main.get_env_int("X_TEST", 7) == 7
    assert main.get_env_flag("X_TEST") is False
    for value in ("true", "True", "1", "yes", " on "):
        monkeypatch.setenv("X_TEST", value)
        assert main.get_env_flag("X_TEST") is True
    monkeypatch.setenv("X_TEST", "false")
    assert main.get_env_flag("X_TEST") is False


def test_settings_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Settings.from_env читает баллы и флаги."""
    monkeypatch.setenv("STUDENT_SCORE", "90")
    monkeypatch.setenv("CURATOR_SCORE", "80")
    monkeypatch.setenv("LOOP_FLAG", "true")
    monkeypatch.setenv("DRY_RUN", "false")
    expected = main.Settings(student_score=90, curator_score=80, loop=True)
    assert main.Settings.from_env() == expected


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (400, Result.FAILED),
        (401, Result.RETRY),
        (403, Result.FAILED),
        (404, Result.FAILED),
        (429, Result.RETRY),
        (500, Result.RETRY),
        (503, Result.RETRY),
    ],
)
def test_result_for_status(status: int, expected: Result) -> None:
    """Повторяем только то, что может пройти при повторе."""
    assert main.result_for_status(status) is expected


def test_keycloak_error() -> None:
    """Текст ошибки из новой и старой темы Keycloak."""
    assert main.keycloak_error(
        '<span id="input-error"> Неверный \n пароль </span>'
    ) == ("Неверный пароль")
    assert (
        main.keycloak_error('<span class="kc-feedback-text">Ошибка</span>') == "Ошибка"
    )
    assert main.keycloak_error("<form></form>") == ""


def test_safe_process_user_survives_bugs(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Неожиданная ошибка разбора ответа не роняет процесс."""

    def broken(_c: dict[str, str], _s: main.Settings) -> Result:
        msg = "id"
        raise KeyError(msg)

    monkeypatch.setattr(main, "process_user", broken)
    with caplog.at_level(logging.ERROR):
        assert main.safe_process_user(CREDS, main.Settings()) is Result.RETRY
    assert "Необработанная ошибка" in caplog.text
