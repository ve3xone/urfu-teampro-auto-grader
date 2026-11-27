import requests
import time
import logging
import json
import os
import random
import uuid
from typing import Any, Optional, Tuple
from datetime import datetime, date
from urllib.parse import urlparse, parse_qs
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'
)

# без таймаута requests может висеть вечно
TIMEOUT = 30
# SystemRandom ради bandit B311: для пауз криптостойкость не нужна, зато не нужно и подавление
_rng = random.SystemRandom()


def get_env_int(name: str, default: int) -> int:
    val = os.environ.get(name)
    if val is None:
        return default
    try:
        return int(val)
    except ValueError:
        logging.warning("Переменная %s не является числом; будем использовать %d", name, default)
        return default


STUDENT_SCORE = get_env_int("STUDENT_SCORE", 100)
CURATOR_SCORE = get_env_int("CURATOR_SCORE", 100)
LOOP_FLAG = os.environ.get("LOOP_FLAG", "False").lower() == "true"
# повторы одного пользователя после неудачи, прежде чем перейти к следующему
USER_RETRIES = 3
USER_RETRY_DELAY = (120, 180)  # секунды


class BadCredentialsError(Exception):
    """Неверный логин или пароль. Повторять бессмысленно, а Keycloak может заблокировать учётку."""


def make_session() -> requests.Session:
    # keys.urfu.ru иногда рвёт TLS-рукопожатие (SSLEOFError), бывают и сбои DNS.
    # Повторяем запрос с паузами 0, 4, 8, 16, 32 с, чтобы не пропускать весь цикл на 5 часов
    retry = Retry(total=5, backoff_factor=2, status_forcelist=(502, 503, 504))
    session = requests.Session()
    adapter = HTTPAdapter(max_retries=retry)
    session.mount('https://', adapter)
    return session


def get_auth_code(session: requests.Session, username: str, password: str, client_id: str,
                  redirect_uri: str) -> Optional[str]:

    # пореверсил пока хватит простых uuid4
    # TODO: потом ещё посмотрю
    state = str(uuid.uuid4())
    nonce = str(uuid.uuid4())

    auth_url = 'https://keys.urfu.ru/auth/realms/urfu-lk/protocol/openid-connect/auth'
    params = {
        'client_id': client_id,
        'redirect_uri': redirect_uri,
        'state': state,
        'response_mode': 'fragment',
        'response_type': 'code',
        'scope': 'openid',
        'nonce': nonce
    }

    try:
        response = session.get(auth_url, params=params, allow_redirects=True, timeout=TIMEOUT)
        soup = BeautifulSoup(response.text, 'html.parser')
        form = soup.find('form')
        if form is None:
            logging.error("[%s] Не найдена форма логина (HTTP %s).", username, response.status_code)
            return None
        action_url = str(form['action'])
        inputs = form.find_all('input')
        data = {inp['name']: inp.get('value', '') for inp in inputs if inp.get('name')}

        data['username'] = username
        data['password'] = password

        response = session.post(action_url, data=data, allow_redirects=False, timeout=TIMEOUT)
        redirect_location = response.headers.get('Location', '')

        parsed_url = urlparse(redirect_location)
        fragment = parsed_url.fragment
        code_data = parse_qs(fragment)

        if 'code' not in code_data:
            # на неверный пароль Keycloak снова отдаёт форму с кодом 200, остальное (5xx и т.п.) считаем временным сбоем
            if response.status_code == 200:
                raise BadCredentialsError(username)
            logging.error("[%s] Ошибка авторизации: HTTP %s без кода.", username, response.status_code)
            return None

        code = code_data['code'][0]
        logging.info("[%s] Успешная авторизация.", username)
        return code
    except BadCredentialsError:
        raise
    except requests.RequestException as e:
        # сеть не ответила и после всех ретраев: пишем одну строку вместо трейсбэка
        logging.error("[%s] Сетевая ошибка при получении auth code: %s", username, e)
        return None
    except Exception:
        logging.exception("[%s] Ошибка при получении auth code", username)
        return None


def get_access_token(session: requests.Session, code: str, client_id: str, redirect_uri: str) -> Optional[str]:
    endpoint = 'https://keys.urfu.ru/auth/realms/urfu-lk/protocol/openid-connect/token'
    form_data = {
        'code': code,
        'grant_type': 'authorization_code',
        'client_id': client_id,
        'redirect_uri': redirect_uri
    }
    try:
        response = session.post(endpoint, data=form_data, timeout=TIMEOUT)
        access_token: Optional[str] = response.json().get('access_token')
        if access_token:
            logging.info("Access token успешно получен.")
        else:
            logging.error("Не удалось получить access token.")
        return access_token
    except Exception:
        logging.exception("Ошибка при получении access_token")
        return None


def get_current_period(session: requests.Session, access_token: str) -> Tuple[Optional[int], Optional[int]]:
    url = 'https://teamproject.urfu.ru/api/v2/filters/periods'
    headers = {'Authorization': f'Bearer {access_token}'}
    try:
        current = session.get(url, headers=headers, timeout=TIMEOUT).json().get('current') or {}
        year = current.get('year')
        term = current.get('term')
        logging.info("Текущий период: %s / семестр %s", year, term)
        return year, term
    except Exception:
        logging.exception('Ошибка в get_current_period')
        return None, None


def get_active_projects(session: requests.Session, access_token: str, year: int, term: int) -> list[dict[str, Any]]:
    url = f'https://teamproject.urfu.ru/api/v2/catalog?status=active&year={year}&semester={term}&size=9&page=1'
    headers = {'Authorization': f'Bearer {access_token}'}
    try:
        response = session.get(url, headers=headers, timeout=TIMEOUT)
    except requests.RequestException as e:
        logging.error("Ошибка запроса [get_active_projects]: %s", e)
        return []

    items: list[dict[str, Any]] = []
    if response.status_code == 200:
        try:
            items = response.json().get('items', [])
        except json.JSONDecodeError as e:
            logging.error("JSON decode error [get_active_projects]: %s", e)
            logging.info("Response content [get_active_projects]: %s", response.text)
    else:
        logging.error("get_active_projects: HTTP %s", response.status_code)

    logging.info("Найдено активных проектов: %d", len(items))
    return items


def get_iteration_scores(session: requests.Session, access_token: str, iteration_id: str) -> dict[str, Any]:
    url = f'https://teamproject.urfu.ru/api/v2/iterations/{iteration_id}/scores'
    headers = {'Authorization': f'Bearer {access_token}'}
    response: dict[str, Any] = session.get(url, headers=headers, timeout=TIMEOUT).json()
    return response


def get_date_from_dict(info_scores_iter: dict[str, Any], key: str) -> date:
    """Безопасно достаёт дату; если её нет, возвращает сегодняшнюю."""
    date_str = (info_scores_iter.get('iteration') or {}).get('gradingPeriod', {}).get(key)
    if isinstance(date_str, str):
        return datetime.strptime(date_str, '%Y-%m-%d').date()
    # date.today() вызываем здесь, а не в дефолте аргумента: дефолт считался один раз при старте
    # и в режиме LOOP_FLAG навсегда оставался датой запуска
    return date.today()


def put_score(session: requests.Session, url: str, headers: dict[str, str], score: int) -> bool:
    try:
        response = session.put(url, headers=headers, json={"score": score}, timeout=TIMEOUT)
    except requests.RequestException as e:
        logging.error("Не удалось выставить оценку (%s): %s", url, e)
        return False
    if not response.ok:
        logging.error("Не удалось выставить оценку (%s): HTTP %s %s", url, response.status_code, response.text[:200])
    return response.ok


def grade_all(session: requests.Session, access_token: str, projects: list[dict[str, Any]],
              student_score: int, curator_score: int) -> bool:
    """True, если все оценки выставлены."""
    put_headers = {'Authorization': f'Bearer {access_token}'}
    all_ok = True

    for project in projects:
        project_id = project['id']
        project_name = project.get('title', 'Без названия')
        logging.info("Обработка проекта: %s (ID: %s)", project_name, project_id)

        iterations_url = f'https://teamproject.urfu.ru/api/v2/workspaces/{project_id}/iterations'
        iterations = session.get(iterations_url, headers=put_headers, timeout=TIMEOUT).json()

        for iteration in iterations:
            ok = grade_iteration(session, access_token, project_name, iteration, student_score, curator_score)
            all_ok = all_ok and ok
    return all_ok


def grade_iteration(session: requests.Session, access_token: str, project_name: str,
                    iteration: dict[str, Any], student_score: int, curator_score: int) -> bool:
    put_headers = {'Authorization': f'Bearer {access_token}'}
    iter_id = iteration['id']
    iter_name = iteration['title']

    info_scores_iter = get_iteration_scores(session, access_token, iter_id)

    begin_date = get_date_from_dict(info_scores_iter, 'beginning')
    today_date = date.today()
    end_date = get_date_from_dict(info_scores_iter, 'ending')

    if today_date < begin_date:
        logging.info("[%s] [%s] Пропускаем итерацию (так как не наступило время для её оценки)",
                     project_name, iter_name)
        return True
    if today_date > end_date:
        logging.info("[%s] [%s] Пропускаем итерацию (так как время для её оценки прошло)",
                     project_name, iter_name)
        return True

    all_ok = put_score(session, f'https://teamproject.urfu.ru/api/v2/iterations/{iter_id}/grades/curator',
                       put_headers, curator_score)
    if all_ok:
        logging.info("[%s] [%s] Выставлен балл куратору - оценка %d", project_name, iter_name, curator_score)

    students = [s for group in info_scores_iter.get('thematicGroups', []) for s in group.get('students', [])]
    for student in students:
        url = f'https://teamproject.urfu.ru/api/v2/iterations/{iter_id}/grades/students/{student["studentId"]}'
        if put_score(session, url, put_headers, student_score):
            logging.info("[%s] [%s] Студент %s - оценка %d",
                         project_name, iter_name, student['person']['fullname'], student_score)
        else:
            all_ok = False
    return all_ok


def process_user(credentials: dict[str, str]) -> bool:
    """True: пользователь обработан. False: временный сбой, стоит повторить."""
    username = credentials['username']
    password = credentials['password']
    client_id = 'teampro'
    redirect_uri = 'https://teamproject.urfu.ru/'

    # with закрывает пул соединений сразу, не дожидаясь GC: процесс живёт неделями
    with make_session() as session:
        code = get_auth_code(session, username, password, client_id, redirect_uri)
        if code is None:
            logging.warning("Прерывание выполнения из-за ошибки авторизации.")
            return False

        access_token = get_access_token(session, code, client_id, redirect_uri)
        if not access_token:
            logging.error("Оценка была не проставлена, так как не удалось получить токен.")
            return False

        year, term = get_current_period(session, access_token)
        if not year:
            logging.warning('Нету года.')
            return False
        if not term:
            logging.warning('Нету семестра.')
            return False

        projects = get_active_projects(session, access_token, year, term)
        if not projects:
            # shortcut: ошибка запроса каталога тоже даёт [] и не повторяется; если такие сбои участятся, различать их
            return True

        return grade_all(session, access_token, projects, STUDENT_SCORE, CURATOR_SCORE)


def process_user_with_retries(credentials: dict[str, str]) -> None:
    username = credentials.get('username')
    for attempt in range(1, USER_RETRIES + 2):  # первая попытка + USER_RETRIES повторов
        try:
            if process_user(credentials):
                return
        except BadCredentialsError:
            logging.error("[%s] Ошибка авторизации: неверный логин или пароль. Повторять не будем.", username)
            return
        except Exception:
            logging.exception("[%s] Необработанная ошибка", username)
        if attempt > USER_RETRIES:
            break
        delay = _rng.uniform(*USER_RETRY_DELAY)
        logging.warning("[%s] Попытка %d/%d не удалась. Повтор через %.0f секунд.",
                        username, attempt, USER_RETRIES + 1, delay)
        time.sleep(delay)
    logging.error("[%s] Все %d попыток не удались, переходим к следующему.", username, USER_RETRIES + 1)


def check_connection(url: str = "https://www.ya.ru") -> bool:
    try:
        response = requests.get(url, timeout=5)
        return response.status_code == 200
    except requests.RequestException:
        return False


def run_once(users: list[dict[str, str]]) -> None:
    if not check_connection():
        logging.error('Интернет недоступен.')
        return
    for credentials in users:
        process_user_with_retries(credentials)
        # чуть подождать между пользователями
        if len(users) > 1:
            delay_users = _rng.uniform(5, 30)
            logging.info("Ждем между пользователями. Пауза на %.1f секунд.", delay_users)
            time.sleep(delay_users)


def main() -> None:
    with open('credentials.json', 'r', encoding='utf-8') as f:
        users = json.load(f)

    while True:
        run_once(users)

        if not LOOP_FLAG:
            logging.info("Работа завершена после одного прохода. Так как LOOP_FLAG=false.")
            break

        global_delay = _rng.uniform(18000, 21600)
        global_delay_hours = global_delay / 3600
        logging.info("Цикл завершён. Пауза на %.2f часов.", global_delay_hours)
        time.sleep(global_delay)


if __name__ == '__main__':
    main()
