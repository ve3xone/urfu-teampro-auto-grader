# urfu-teampro-auto-grader

Скрипт выставляет баллы во всех активных проектах на портале teamproject.urfu.ru: входит под учётной записью УрФУ, находит итерации, у которых сейчас открыт период оценивания, и ставит оценку куратору и всем студентам.

## Учётные записи

Логин и пароль от учётной записи УрФУ можно передать тремя способами.

### 1. Файл credentials.json

```json
[
  {
    "username": "user1@example.com",
    "password": "your_password1"
  }
]
```

Можно указать несколько учётных записей (удобно взять учётки всех участников проекта, чтобы у всех автоматически ставились нужные баллы):
```json
[
  {
    "username": "user1@example.com",
    "password": "your_password1"
  },
  {
    "username": "user2@example.com",
    "password": "your_password2"
  }
]
```

Записи с адресом `@example.com` из шаблона скрипт пропускает. Чтобы случайно не закоммитить свой пароль, после правки файла можно выполнить `git update-index --skip-worktree credentials.json`.

### 2. Переменные окружения или файл .env

Для одной учётной записи можно не трогать credentials.json, а задать `URFU_USERNAME` и `URFU_PASSWORD`. Для docker удобно положить их в файл `.env` рядом с `docker-compose.yml` (он в `.gitignore`):
```
URFU_USERNAME=user1@urfu.me
URFU_PASSWORD=your_password1
```
Этот способ нужен и тогда, когда Docker удалённый (`docker context`): bind mount `./credentials.json` там не видит файлы проекта, а `.env` читает сам `docker compose`.

### 3. Ввод в терминале

Если credentials.json не заполнен и переменных нет, при запуске из терминала скрипт спросит логин и пароль (пароль при вводе не виден).

## Настройки

| Переменная | По умолчанию | Что делает |
|---|---|---|
| `STUDENT_SCORE` | `100` | балл студентам |
| `CURATOR_SCORE` | `100` | балл куратору |
| `LOOP_FLAG` | `false` (в docker-compose `true`) | `true`: повторять проход каждые 5-6 часов, иначе один проход и выход |
| `DRY_RUN` | `false` | `true`: только написать в лог, что было бы выставлено, ничего не меняя на портале |
| `LOG_LEVEL` | `INFO` | `DEBUG` дополнительно пишет ответы API |
| `URFU_USERNAME`, `URFU_PASSWORD` | | учётная запись вместо credentials.json |

Без `LOOP_FLAG` скрипт завершается с кодом 0, если всё выставлено, и с кодом 1, если что-то не вышло: так его удобно запускать из cron или планировщика задач.

Неверный пароль, ответы 403 и 404 скрипт не повторяет (повтор не поможет, а Keycloak может заблокировать учётку). Сетевые сбои, ответы 5xx и истёкший токен повторяет до трёх раз с паузой 2-3 минуты.

## Запуск

Нужен Python 3.11 или новее (в docker используется 3.14).
```bash
pip install -r requirements.txt
python main.py
```

Проверить, что вход работает и какие оценки будут выставлены, ничего не меняя:
```bash
DRY_RUN=true python main.py
```
В PowerShell: `$env:DRY_RUN="true"; python main.py`.

### Через docker

```bash
docker compose up -d
docker compose logs -f
```
В `docker-compose.yml` включён `LOOP_FLAG=true`: контейнер работает в фоне и сам повторяет проход. Один проход без цикла:
```bash
docker compose run --rm -e LOOP_FLAG=false auto-grader
```

Баллы и другие настройки можно поменять в `.env` (например, `STUDENT_SCORE=90`) или прямо в [docker-compose.yml](docker-compose.yml).

## Разработка

```bash
pip install -r requirements.txt pytest pytest-cov mypy types-requests ruff
pytest --cov=main
ruff check .
mypy main.py tests
```
Тесты поднимают фейковый портал на localhost, наружу запросы не уходят.

Зависимости закреплены с хешами в `requirements.txt`, он собирается из `requirements.in` командой из комментария в [Dockerfile](Dockerfile).
