"""Выставляет баллы во всех активных проектах портала teamproject.urfu.ru.

Скрипт входит в Keycloak УрФУ под каждой учётной записью, находит итерации,
где сейчас открыт период оценивания, и ставит оценку куратору и студентам.
"""

from __future__ import annotations

import enum
import getpass
import json
import logging
import os
import random
import sys
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from http import HTTPStatus
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import parse_qs, urlparse

import requests
from bs4 import BeautifulSoup, Tag
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

log = logging.getLogger("auto_grader")
# SystemRandom ради bandit B311: для пауз криптостойкость не нужна,
# зато не нужно и подавление
_rng = random.SystemRandom()


class Portal(NamedTuple):
    """Адреса портала УрФУ и параметры запросов к нему."""

    realm_url: str = "https://keys.urfu.ru/auth/realms/urfu-lk"
    api_url: str = "https://teamproject.urfu.ru/api/v2"
    client_id: str = "teampro"
    redirect_uri: str = "https://teamproject.urfu.ru/"
    # без таймаута requests может висеть вечно
    timeout: float = 30
    # каталог отдаётся страницами по 9 проектов, как в веб-интерфейсе
    page_size: int = 9
    # предел страниц страхует от вечного цикла, если API начнёт игнорировать page
    max_pages: int = 50


class Pacing(NamedTuple):
    """Повторы и паузы, секунды."""

    # повторы пользователя после временного сбоя, прежде чем перейти к следующему
    user_retries: int = 3
    user_retry_delay: tuple[float, float] = (120, 180)
    users_delay: tuple[float, float] = (5, 30)
    # пауза между проходами в режиме LOOP_FLAG
    loop_delay: tuple[float, float] = (5 * 3600, 6 * 3600)
    # короткий обрыв интернета не должен срывать весь проход
    connection_attempts: int = 5
    connection_delay: float = 60
    connection_url: str = "https://ya.ru"


class Settings(NamedTuple):
    """Настройки запуска."""

    student_score: int = 100
    curator_score: int = 100
    # бесконечный цикл; между проходами пауза Pacing.loop_delay
    loop: bool = False
    # только писать в лог, что было бы выставлено, ничего не меняя на портале
    dry_run: bool = False
    credentials_file: str = "credentials.json"
    portal: Portal = Portal()
    pacing: Pacing = Pacing()

    @classmethod
    def from_env(cls) -> Settings:
        """Читает STUDENT_SCORE, CURATOR_SCORE, LOOP_FLAG и DRY_RUN."""
        return cls(
            student_score=get_env_int("STUDENT_SCORE", 100),
            curator_score=get_env_int("CURATOR_SCORE", 100),
            loop=get_env_flag("LOOP_FLAG"),
            dry_run=get_env_flag("DRY_RUN"),
        )


class Result(enum.IntEnum):
    """Итог операции. При объединении берётся худший: max(a, b).

    OK равен 0 и потому ложен: сравнивайте через ``is``, не через bool.
    """

    OK = 0
    # постоянная ошибка (403, 404, неверный пароль): повтор не поможет
    FAILED = 1
    # временный сбой (сеть, 5xx, истёкший токен): стоит повторить
    RETRY = 2


class ApiError(Exception):
    """Запрос к API не удался; ``result`` говорит, стоит ли повторять."""

    def __init__(self, message: str, result: Result) -> None:
        """Сохраняет сообщение и вид ошибки."""
        super().__init__(message)
        self.result = result


def get_env_int(name: str, default: int) -> int:
    """Читает целое из переменной окружения; если не вышло, возвращает default."""
    raw = os.environ.get(name)
    value = default
    if raw is not None:
        try:
            value = int(raw)
        except ValueError:
            log.warning("Переменная %s не является числом; берём %d", name, default)
    return value


def get_env_flag(name: str) -> bool:
    """Читает флаг из переменной окружения: true, 1, yes и on включают флаг."""
    return os.environ.get(name, "").strip().lower() in {"true", "1", "yes", "on"}


def result_for_status(status: int) -> Result:
    """Решает по HTTP-коду ошибки, поможет ли повтор."""
    # 401: токен Keycloak живёт минуты и мог истечь посреди прохода
    transient = {HTTPStatus.UNAUTHORIZED, HTTPStatus.TOO_MANY_REQUESTS}
    if status in transient or status >= HTTPStatus.INTERNAL_SERVER_ERROR:
        return Result.RETRY
    return Result.FAILED


def urfu_today() -> date:
    """Сегодняшняя дата по Екатеринбургу.

    Периоды оценивания на портале заданы по Екатеринбургу (UTC+5, без летнего
    времени), но в контейнере часы идут по UTC: от 00:00 до 05:00 дата была бы
    вчерашней, и скрипт пытался бы оценить уже закрытую итерацию.
    """
    return datetime.now(timezone(timedelta(hours=5))).date()


def make_session() -> requests.Session:
    """Создаёт сессию, которая повторяет запрос при сетевых сбоях."""
    # keys.urfu.ru иногда рвёт TLS-рукопожатие (SSLEOFError), бывают и сбои DNS.
    # Повторяем запрос через паузы 0, 4, 8, 16, 32 секунды
    retry = Retry(total=5, backoff_factor=2, status_forcelist=(502, 503, 504))
    session = requests.Session()
    session.mount("https://", HTTPAdapter(max_retries=retry))
    return session


def find_tag(html: str, name: str) -> Tag | None:
    """Первый тег name в HTML или None."""
    found = BeautifulSoup(html, "html.parser").find(name)
    return found if isinstance(found, Tag) else None


def keycloak_error(html: str) -> str:
    """Текст ошибки входа на странице Keycloak или пустая строка."""
    soup = BeautifulSoup(html, "html.parser")
    node = soup.find(id="input-error") or soup.find(class_="kc-feedback-text")
    # split/join схлопывает переносы строк и отступы из HTML-шаблона
    return " ".join(node.get_text(" ").split()) if isinstance(node, Tag) else ""


def login_form(
    session: requests.Session, portal: Portal
) -> tuple[str, dict[str, str]] | None:
    """Открывает страницу входа Keycloak и разбирает форму: адрес и поля."""
    params = {
        "client_id": portal.client_id,
        "redirect_uri": portal.redirect_uri,
        "state": str(uuid.uuid4()),
        "response_mode": "fragment",
        "response_type": "code",
        "scope": "openid",
        "nonce": str(uuid.uuid4()),
    }
    response = session.get(
        f"{portal.realm_url}/protocol/openid-connect/auth",
        params=params,
        timeout=portal.timeout,
    )
    form = find_tag(response.text, "form")
    if form is None:
        log.warning("Форма входа не найдена (HTTP %s).", response.status_code)
        return None
    action = form.get("action")
    if not isinstance(action, str):
        log.warning("Форма входа без адреса (HTTP %s).", response.status_code)
        return None
    fields = {
        str(inp["name"]): str(inp.get("value", ""))
        for inp in form.find_all("input")
        if inp.get("name")
    }
    return action, fields


def login_failure(username: str, response: requests.Response) -> Result:
    """Разбирает ответ Keycloak, в котором нет кода авторизации."""
    # на неверный пароль (и на требование сменить пароль) Keycloak снова отдаёт
    # страницу входа (HTTP 200): повторять бессмысленно, учётку могут заблокировать
    if response.status_code == HTTPStatus.OK:
        reason = keycloak_error(response.text) or "неверный логин или пароль"
        log.error("[%s] Вход не удался: %s. Повторять не будем.", username, reason)
        return Result.FAILED
    log.warning("[%s] Ошибка авторизации: HTTP %s.", username, response.status_code)
    return Result.RETRY


def get_auth_code(
    session: requests.Session, portal: Portal, username: str, password: str
) -> str | Result:
    """Проходит форму входа и возвращает authorization code или итог неудачи."""
    form = login_form(session, portal)
    if form is None:
        return Result.RETRY
    action, fields = form
    response = session.post(
        action,
        data={**fields, "username": username, "password": password},
        allow_redirects=False,
        timeout=portal.timeout,
    )
    location = urlparse(response.headers.get("Location", ""))
    code = parse_qs(location.fragment).get("code")
    if code:
        return code[0]
    return login_failure(username, response)


def get_access_token(
    session: requests.Session, portal: Portal, code: str
) -> str | Result:
    """Меняет authorization code на access token."""
    form_data = {
        "code": code,
        "grant_type": "authorization_code",
        "client_id": portal.client_id,
        "redirect_uri": portal.redirect_uri,
    }
    response = session.post(
        f"{portal.realm_url}/protocol/openid-connect/token",
        data=form_data,
        timeout=portal.timeout,
    )
    try:
        payload = response.json()
    except ValueError:
        payload = None
    token = payload.get("access_token") if isinstance(payload, dict) else None
    if isinstance(token, str) and token:
        return token
    log.warning("Access token не получен (HTTP %s).", response.status_code)
    return Result.RETRY


def login(
    session: requests.Session, portal: Portal, username: str, password: str
) -> str | Result:
    """Входит в Keycloak: access token или итог неудачи."""
    try:
        code = get_auth_code(session, portal, username, password)
        token = (
            code
            if isinstance(code, Result)
            else get_access_token(session, portal, code)
        )
    except requests.RequestException as e:
        # сеть не ответила и после всех ретраев: одна строка вместо трейсбэка
        log.warning("[%s] Сетевая ошибка при входе: %s", username, e)
        token = Result.RETRY
    if isinstance(token, str):
        log.info("[%s] Успешная авторизация.", username)
    return token


def get_date_from_dict(info_scores_iter: dict[str, Any], key: str) -> date:
    """Дата периода оценивания; если её нет или она нечитаема, то сегодняшняя."""
    iteration = info_scores_iter.get("iteration")
    period = iteration.get("gradingPeriod") if isinstance(iteration, dict) else None
    value = period.get(key) if isinstance(period, dict) else None
    parsed = None
    if isinstance(value, str):
        try:
            # [:10] отрезает время, если API пришлёт 2026-01-02T00:00:00
            parsed = date.fromisoformat(value[:10])
        except ValueError:
            log.warning("Дату %s=%r разобрать не удалось", key, value)
    # сегодняшнюю дату берём при вызове: в режиме LOOP_FLAG процесс живёт неделями
    return parsed or urfu_today()


def grading_opened(info_scores_iter: dict[str, Any]) -> bool | None:
    """Флаг isGradingOpened из ответа портала или None, если флага нет."""
    iteration = info_scores_iter.get("iteration")
    flag = iteration.get("isGradingOpened") if isinstance(iteration, dict) else None
    return flag if isinstance(flag, bool) else None


def in_grading_period(info_scores_iter: dict[str, Any], label: str) -> bool:
    """Открыто ли сейчас оценивание итерации.

    Портал сам сообщает это флагом isGradingOpened, и он надёжнее дат.
    Если флага нет, сверяем даты периода оценивания.
    """
    opened = grading_opened(info_scores_iter)
    if opened is None:
        return in_grading_dates(info_scores_iter, label)
    if not opened:
        log.info("%s Пропускаем итерацию (оценивание закрыто)", label)
    return opened


def in_grading_dates(info_scores_iter: dict[str, Any], label: str) -> bool:
    """Попадает ли сегодняшняя дата в период оценивания итерации."""
    today = urfu_today()
    if today < get_date_from_dict(info_scores_iter, "beginning"):
        log.info("%s Пропускаем итерацию (её оценка ещё не началась)", label)
        return False
    if today > get_date_from_dict(info_scores_iter, "ending"):
        log.info("%s Пропускаем итерацию (время для её оценки прошло)", label)
        return False
    return True


def iteration_students(info_scores_iter: dict[str, Any]) -> list[dict[str, Any]]:
    """Студенты итерации из всех тематических групп."""
    groups = info_scores_iter.get("thematicGroups")
    if not isinstance(groups, list):
        return []
    return [
        student
        for group in groups
        if isinstance(group, dict) and isinstance(group.get("students"), list)
        for student in group["students"]
        if isinstance(student, dict)
    ]


class Grader(NamedTuple):
    """Выставляет оценки от имени одного вошедшего пользователя."""

    session: requests.Session
    token: str
    settings: Settings

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str | int] | None = None,
        body: dict[str, int] | None = None,
    ) -> requests.Response:
        """Запрос к API портала: подставляет токен и таймаут."""
        portal = self.settings.portal
        return self.session.request(
            method,
            f"{portal.api_url}/{path}",
            headers={"Authorization": f"Bearer {self.token}"},
            params=params,
            json=body,
            timeout=portal.timeout,
        )

    def get(self, path: str, params: dict[str, str | int] | None = None) -> object:
        """GET к API портала, разобранный JSON.

        Raises:
            ApiError: сеть, HTTP-ошибка или ответ не JSON.
        """
        try:
            response = self._request("GET", path, params=params)
        except requests.RequestException as e:
            msg = f"GET {path}: {e}"
            raise ApiError(msg, Result.RETRY) from e
        if not response.ok:
            msg = f"GET {path}: HTTP {response.status_code}"
            raise ApiError(msg, result_for_status(response.status_code))
        log.debug("GET %s -> %s", path, response.text[:2000])
        try:
            data: object = response.json()
        except ValueError as e:
            # вместо JSON бывает HTML-заглушка на время работ
            msg = f"GET {path}: ответ не JSON"
            raise ApiError(msg, Result.RETRY) from e
        return data

    def put_score(self, path: str, score: int) -> Result:
        """Выставляет оценку; в режиме DRY_RUN только пишет в лог."""
        if self.settings.dry_run:
            log.info("[DRY_RUN] PUT %s score=%d", path, score)
            return Result.OK
        try:
            response = self._request("PUT", path, body={"score": score})
        except requests.RequestException as e:
            log.warning("Оценка не выставлена (%s): %s", path, e)
            return Result.RETRY
        result = Result.OK if response.ok else result_for_status(response.status_code)
        if result is not Result.OK:
            level = logging.WARNING if result is Result.RETRY else logging.ERROR
            log.log(
                level,
                "Оценка не выставлена (%s): HTTP %s %s",
                path,
                response.status_code,
                response.text[:200],
            )
        return result

    def current_period(self) -> tuple[object, object]:
        """Текущий учебный год и семестр.

        Raises:
            ApiError: запрос не удался или в ответе нет текущего периода.
        """
        data = self.get("filters/periods")
        current = data.get("current") if isinstance(data, dict) else None
        year = current.get("year") if isinstance(current, dict) else None
        term = current.get("term") if isinstance(current, dict) else None
        if not year or not term:
            # повтор не поможет: периода нет (каникулы?) или поменялся формат
            msg = f"в ответе нет текущего периода: {current!r}"
            raise ApiError(msg, Result.FAILED)
        log.info("Текущий период: %s / семестр %s", year, term)
        return year, term

    def active_projects(self, year: object, term: object) -> list[dict[str, Any]]:
        """Активные проекты пользователя за период по всем страницам каталога.

        Raises:
            ApiError: запрос страницы не удался или в ответе нет списка items.
        """
        portal = self.settings.portal
        projects: list[dict[str, Any]] = []
        seen: set[object] = set()
        for page in range(1, portal.max_pages + 1):
            params: dict[str, str | int] = {
                "status": "active",
                "year": str(year),
                "semester": str(term),
                "size": portal.page_size,
                "page": page,
            }
            data = self.get("catalog", params)
            items = data.get("items") if isinstance(data, dict) else None
            if not isinstance(items, list):
                msg = "catalog: в ответе нет списка items"
                raise ApiError(msg, Result.RETRY)
            new = [p for p in items if isinstance(p, dict) and p.get("id") not in seen]
            projects.extend(new)
            seen.update(p.get("id") for p in new)
            if len(items) < portal.page_size or not new:
                break
        log.info("Найдено активных проектов: %d", len(projects))
        return projects

    def run(self, username: str) -> Result:
        """Оценивает все активные проекты пользователя."""
        try:
            year, term = self.current_period()
            projects = self.active_projects(year, term)
        except ApiError as e:
            log.warning("[%s] %s", username, e)
            return e.result
        return max((self.grade_project(p) for p in projects), default=Result.OK)

    def grade_project(self, project: dict[str, Any]) -> Result:
        """Оценивает все итерации проекта; сбой в одной не мешает остальным."""
        project_id = project.get("id")
        project_name = str(project.get("title") or "Без названия")
        log.info("Обработка проекта: %s (ID: %s)", project_name, project_id)
        try:
            data = self.get(f"workspaces/{project_id}/iterations")
        except ApiError as e:
            log.warning("[%s] Итерации не получены: %s", project_name, e)
            return e.result
        iterations = data if isinstance(data, list) else None
        if iterations is None:
            log.warning("[%s] Странный список итераций: %r", project_name, data)
            return Result.RETRY
        result = Result.OK
        for iteration in iterations:
            if isinstance(iteration, dict) and iteration.get("id") is not None:
                result = max(result, self.grade_iteration(project_name, iteration))
        return result

    def iteration_scores(self, iter_id: object, label: str) -> dict[str, Any] | Result:
        """Оценки и период оценивания итерации или итог неудачи."""
        try:
            info = self.get(f"iterations/{iter_id}/scores")
        except ApiError as e:
            log.warning("%s Оценки итерации не получены: %s", label, e)
            return e.result
        if isinstance(info, dict):
            return info
        log.warning("%s Странный ответ на запрос оценок: %r", label, info)
        return Result.RETRY

    def grade_iteration(self, project_name: str, iteration: dict[str, Any]) -> Result:
        """Ставит оценки куратору и студентам, если идёт период оценивания."""
        iter_id = iteration["id"]
        label = f"[{project_name}] [{iteration.get('title') or iter_id}]"
        info = self.iteration_scores(iter_id, label)
        if isinstance(info, Result):
            return info
        if not in_grading_period(info, label):
            return Result.OK
        return self.put_iteration_grades(iter_id, label, info)

    def put_iteration_grades(
        self, iter_id: object, label: str, info: dict[str, Any]
    ) -> Result:
        """Ставит оценку куратору и всем студентам итерации."""
        curator = info.get("curator")
        result = self.set_score(
            f"iterations/{iter_id}/grades/curator",
            curator.get("score") if isinstance(curator, dict) else None,
            self.settings.curator_score,
            f"{label} Куратор",
        )
        for student in iteration_students(info):
            result = max(result, self.grade_student(iter_id, label, student))
        return result

    def grade_student(
        self, iter_id: object, label: str, student: dict[str, Any]
    ) -> Result:
        """Ставит оценку одному студенту."""
        student_id = student.get("studentId")
        person = student.get("person")
        name = person.get("fullname") if isinstance(person, dict) else None
        if student_id is None:
            log.warning("%s Студент %s без studentId, пропускаем", label, name)
            return Result.FAILED
        return self.set_score(
            f"iterations/{iter_id}/grades/students/{student_id}",
            student.get("score"),
            self.settings.student_score,
            f"{label} Студент {name or student_id}",
        )

    def set_score(self, path: str, current: object, score: int, who: str) -> Result:
        """Ставит оценку, если сейчас стоит другая; who нужен для лога."""
        # повторный PUT того же балла каждые 5-6 часов ничего не меняет,
        # только лишний раз дёргает портал
        if current == score:
            log.info("%s - оценка %d уже стоит", who, score)
            return Result.OK
        result = self.put_score(path, score)
        if result is Result.OK:
            log.info("%s - оценка %d", who, score)
        return result


def process_user(credentials: dict[str, str], settings: Settings) -> Result:
    """Входит под учётной записью и оценивает все её активные проекты."""
    username = credentials["username"]
    # with закрывает пул соединений сразу, не дожидаясь GC: процесс живёт неделями
    with make_session() as session:
        token = login(session, settings.portal, username, credentials["password"])
        if isinstance(token, Result):
            return token
        return Grader(session, token, settings).run(username)


def safe_process_user(credentials: dict[str, str], settings: Settings) -> Result:
    """Как process_user, но неожиданная ошибка в ответе API не роняет процесс."""
    try:
        return process_user(credentials, settings)
    except (requests.RequestException, LookupError, TypeError, ValueError):
        log.exception("[%s] Необработанная ошибка", credentials.get("username"))
        return Result.RETRY


def process_user_with_retries(credentials: dict[str, str], settings: Settings) -> bool:
    """Обрабатывает пользователя, повторяя после временных сбоев.

    Returns:
        True, если выставлено всё.
    """
    username = credentials.get("username")
    pacing = settings.pacing
    attempts = pacing.user_retries + 1
    result = Result.RETRY
    for attempt in range(1, attempts + 1):
        result = safe_process_user(credentials, settings)
        if result is not Result.RETRY or attempt == attempts:
            break
        delay = _rng.uniform(*pacing.user_retry_delay)
        log.warning(
            "[%s] Попытка %d/%d не удалась. Повтор через %.0f секунд.",
            username,
            attempt,
            attempts,
            delay,
        )
        time.sleep(delay)
    if result is Result.FAILED:
        log.error("[%s] Выставлено не всё, повтор не поможет (причина выше).", username)
    elif result is Result.RETRY:
        log.error("[%s] Ни одна из %d попыток не удалась.", username, attempts)
    return result is Result.OK


def check_connection(url: str) -> bool:
    """Есть ли интернет: годится любой HTTP-ответ (ya.ru может ответить капчей)."""
    try:
        requests.head(url, timeout=5, allow_redirects=False).close()
    except requests.RequestException:
        return False
    return True


def wait_for_connection(pacing: Pacing) -> bool:
    """Ждёт интернет несколько минут, чтобы короткий обрыв не срывал проход."""
    for attempt in range(1, pacing.connection_attempts + 1):
        if check_connection(pacing.connection_url):
            return True
        if attempt < pacing.connection_attempts:
            log.warning(
                "Интернета нет, проверим снова через %.0f секунд (%d/%d).",
                pacing.connection_delay,
                attempt,
                pacing.connection_attempts,
            )
            time.sleep(pacing.connection_delay)
    return False


def run_once(users: list[dict[str, str]], settings: Settings) -> bool:
    """Один проход по всем пользователям. True, если выставлено всё и всем."""
    if not wait_for_connection(settings.pacing):
        log.error("Интернет недоступен.")
        return False
    all_ok = True
    for index, credentials in enumerate(users):
        if index:
            delay = _rng.uniform(*settings.pacing.users_delay)
            log.info("Ждем между пользователями. Пауза на %.1f секунд.", delay)
            time.sleep(delay)
        all_ok = process_user_with_retries(credentials, settings) and all_ok
    return all_ok


def load_json(path: Path) -> object:
    """Содержимое JSON-файла или None, если файла нет или он битый."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        log.warning("Файл %s не найден.", path)
    except (OSError, ValueError) as e:
        # IsADirectoryError: bind mount несуществующего файла создаёт вместо него папку
        log.warning("Файл %s не прочитан: %s", path, e)
    return None


def parse_user(entry: object) -> dict[str, str] | None:
    """Учётная запись из элемента credentials.json или None, если она неполная."""
    if not isinstance(entry, dict):
        return None
    username = entry.get("username")
    password = entry.get("password")
    valid_username = isinstance(username, str) and bool(username.strip())
    if valid_username and isinstance(password, str) and password:
        return {"username": str(username).strip(), "password": password}
    return None


def parse_users(raw: object, path: Path) -> list[dict[str, str]]:
    """Проверяет содержимое credentials.json; плохие и шаблонные записи пропускает."""
    if not isinstance(raw, list):
        if raw is not None:
            log.error("Файл %s должен содержать список учётных записей [{...}].", path)
        return []
    users = []
    for number, entry in enumerate(raw, 1):
        user = parse_user(entry)
        if user is None:
            log.error("%s, запись %d: нужны username и password.", path, number)
        elif user["username"].endswith("@example.com"):
            # адрес из шаблона: входить под ним бессмысленно
            log.warning("%s, запись %d: пример из шаблона, пропускаем.", path, number)
        else:
            users.append(user)
    return users


def prompt_credentials() -> list[dict[str, str]]:
    """Спрашивает логин и пароль в терминале; пароль при вводе не виден."""
    log.info("Учётные данные не заданы. Введите логин и пароль УрФУ.")
    try:
        username = input("Логин: ").strip()
        password = getpass.getpass("Пароль: ")
    except EOFError:
        return []
    if not username or not password:
        return []
    return [{"username": username, "password": password}]


def load_users(path: Path) -> list[dict[str, str]]:
    """Учётные записи из URFU_USERNAME/URFU_PASSWORD, из файла или из терминала."""
    env_username = os.environ.get("URFU_USERNAME", "").strip()
    env_password = os.environ.get("URFU_PASSWORD", "")
    if env_username and env_password:
        return [{"username": env_username, "password": env_password}]
    users = parse_users(load_json(path), path)
    if not users and sys.stdin is not None and sys.stdin.isatty():
        users = prompt_credentials()
    return users


def main() -> int:
    """Точка входа. Код возврата 0, если в последнем проходе выставлено всё."""
    level_name = os.environ.get("LOG_LEVEL", "INFO").upper()
    logging.basicConfig(
        level=logging.getLevelNamesMapping().get(level_name, logging.INFO),
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    settings = Settings.from_env()
    users = load_users(Path(settings.credentials_file))
    if not users:
        log.error(
            "Нет учётных записей: заполните %s или задайте URFU_USERNAME и "
            "URFU_PASSWORD.",
            settings.credentials_file,
        )
        return 1
    if settings.dry_run:
        log.warning("DRY_RUN: оценки не выставляются, только пишем их в лог.")
    all_ok = run_once(users, settings)
    while settings.loop:
        delay = _rng.uniform(*settings.pacing.loop_delay)
        log.info("Цикл завершён. Пауза на %.2f часов.", delay / 3600)
        time.sleep(delay)
        all_ok = run_once(users, settings)
    log.info("Работа завершена после одного прохода, так как LOOP_FLAG=false.")
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
