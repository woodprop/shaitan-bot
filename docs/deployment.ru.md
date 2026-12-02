# Инструкция по развёртыванию Shaitan Bot на Linux VPS

Русская версия `docs/deployment.md`. Если версии расходятся, верной считается английская.

Инструкция ведёт оператора от чистого Linux VPS до сервиса под присмотром systemd, который
переживает перезагрузку, читает отслеживаемые чаты и отправляет карточки лидов в группу продаж.
Команды вводятся как написано, кроме мест с `<заполнителем>`. Все секреты здесь — заполнители:
никогда не вставляйте настоящие значения в чаты, тикеты, коммиты или этот файл.

Охвачен код до фазы 4 включительно: приём сообщений, движок правил, хранилище лидов,
уведомления в Telegram, контроль всплесков, алерты о тишине, ежедневный дайджест и watchdog
«глухого» клиента. Google Sheets (фаза 5) и админ-бота (фаза 6) пока нет; чаты и правила
управляются через CLI.

Связанные документы:

- `docs/phase1-vps-runbook.md` — приёмочные проверки фазы 1 (HC-1…HC-5, HC-P3-4).
- `docs/phase4-notifier-runbook.md` — настройки нотификатора, решения оператора, живые проверки
  HC-P4-1…HC-P4-7, коды выхода и известные ограничения.

> **Статус.** Сервис ещё ни разу не запускался вживую. Юнит systemd ниже следует решениям из
> `.claude/CLAUDE.md` (systemd, `Restart=always`, env-файл с владельцем root, `StateDirectory`),
> но на образе VDSina ещё не проверен. Формальная работа над supervision — фаза 7. Сверяйте
> каждую строку «Ожидается» и сообщайте о расхождениях, а не обходите их.

## Раскладка

| Что | Путь | Владелец и права |
| --- | ---- | ---------------- |
| Код и virtualenv | `/opt/shaitan-bot` | `shaitan:shaitan` |
| Секреты и настройки | `/etc/shaitan-bot/bot.env` | `root:shaitan`, `0640` |
| Состояние: БД, сессия Telethon, lock, spool | `/var/lib/shaitan-bot` | `shaitan:shaitan`, `0750` (файл сессии `0600`) |
| Юнит systemd | `/etc/systemd/system/shaitan-bot.service` | `root:root`, `0644` |
| Логи | journald (`journalctl -u shaitan-bot`) | |

Сервис работает от непривилегированного системного пользователя `shaitan`. От root выполняются
только шаги установки.

## 1. Что подготовить заранее

Без этого сервис не запустится.

1. **Свои `api_id` и `api_hash`** с <https://my.telegram.org> (API development tools).
   Никогда не берите значения из примеров кода: общие ключи провоцируют flood-ошибки и баны.
2. **Отдельный аккаунт юзербота**: номер телефона (в международном формате), доступ к кодам
   входа и паролю 2FA. Аккаунт уже должен состоять во всех отслеживаемых чатах.
   **Вступайте в чаты вручную с этого аккаунта.** Бот сам в чаты не вступает.
3. **Бот для уведомлений** от @BotFather (`/newbot`) и его токен.
4. **Группа продаж** (получает карточки лидов) и, по желанию, **ops-чат** (алерты, ежедневный
   дайджест, уведомление о старте). Добавьте бота в оба чата вручную. Если писать в чате могут
   только админы, сделайте бота администратором.
5. **Маркированные chat id** группы продаж, ops-чата и каждого отслеживаемого чата. Ссылка на
   приватную супергруппу `https://t.me/c/<id>/<msg>` даёт `<id>`; маркированный id — `-100<id>`.
6. **Правила для наполнения**: названия ниш, ключевые слова, стоп-слова и какой чат питает какую
   нишу.
7. **Второй аккаунт Telegram**, который может писать в тестовый отслеживаемый чат, — для
   smoke-теста. Сообщения самого юзербота игнорируются.

Правила, которые легко нарушить:

- Чат-получатель (группа продаж или ops-чат) **никогда** не должен быть отслеживаемым. Иначе
  сервис отказывается стартовать с кодом выхода 2.
- Каждый продавец должен состоять в каждой отслеживаемой приватной супергруппе, иначе ссылка
  `t.me/c/...` в карточке у него не откроется.
- Никогда не запускайте две копии сервиса или сервис вместе с `login.py` на одном аккаунте.
  Блокировка экземпляра отклонит вторую копию с кодом выхода 3.

## 2. Подготовка сервера

Выполнять от root или через `sudo`. Команды рассчитаны на Debian или Ubuntu.

```bash
apt-get update
apt-get install -y git curl ca-certificates sqlite3

# Системный пользователь без пароля; домашний каталог нужен только для Python и кэша uv.
useradd --system --create-home --home-dir /home/shaitan --shell /bin/bash shaitan

install -d -m 0755 -o shaitan -g shaitan /opt/shaitan-bot
install -d -m 0750 -o shaitan -g shaitan /var/lib/shaitan-bot
install -d -m 0750 -o root    -g shaitan /etc/shaitan-bot
```

Проверьте, что VPS достаёт до Bot API Telegram:

```bash
curl -sS -o /dev/null -m 10 -w "%{http_code}\n" https://api.telegram.org/
```

Ожидается: HTTP-код вроде `302` или `200`. Таймаут значит, что с этого сервера бот не сможет
отправлять карточки; сначала почините сеть.

Проверьте часы: от них зависят время лидов, расписание дайджеста и алерты о тишине.

```bash
timedatectl status    # ожидается "System clock synchronized: yes"
```

## 3. Установка uv и кода

Всё в этом разделе выполняется от пользователя `shaitan`.

```bash
sudo -iu shaitan
curl -LsSf https://astral.sh/uv/install.sh | sh    # ставит uv в ~/.local/bin
source ~/.local/bin/env                            # или откройте новую оболочку
uv --version
```

Склонируйте репозиторий. Для приватного репозитория сначала добавьте пользователю `shaitan`
deploy key только на чтение.

```bash
git clone <repository-url> /opt/shaitan-bot
cd /opt/shaitan-bot
git checkout <ветка-или-тег-для-развёртывания>
```

Пока ветки фаз не слиты, разворачиваемый код лежит в последней ветке фазы (сейчас
`gsd/phase-04-notifier-burst-control-heartbeat`). Запишите, какой коммит разворачиваете:
`git rev-parse --short HEAD`.

### Один раз прогоните тесты на сервере

Тесты писались на Windows, где 12 тестов только для POSIX (права файлов, umask, настоящий
`SIGTERM`) ни разу не запускались. Они должны пройти здесь, прежде чем доверять сервису.

```bash
uv sync --frozen                 # ставит Python 3.14 и все зависимости, включая dev-инструменты
uv run pytest -q -rs
```

Ожидается: код выхода 0 и **ни одного пропущенного теста** (`-rs` выводит причину любого
пропуска). На Windows падает `tests/test_lock.py::test_lock_is_acquirable_after_holder_is_killed`;
на Linux он обязан пройти. Любое падение блокирует развёртывание: сообщите о нём, дальше не идите.

Затем уберите dev-инструменты из рабочего окружения:

```bash
uv sync --frozen --no-dev
.venv/bin/python -c "import sys, telethon, aiogram; print(sys.version_info[:2], telethon.__version__, aiogram.__version__)"
exit                             # обратно в админскую оболочку
```

Ожидается: `(3, 14)`, версия Telethon `1.46.x` и версия aiogram `3.x`.

## 4. Секреты и настройки

Создайте env-файл от root. Это единственное место, где хранятся секреты.

```bash
install -m 0640 -o root -g shaitan /opt/shaitan-bot/.env.example /etc/shaitan-bot/bot.env
editor /etc/shaitan-bot/bot.env
```

Заполните значения:

| Переменная | Значение |
| ---------- | -------- |
| `TG_API_ID`, `TG_API_HASH` | Ваши значения с my.telegram.org |
| `TG_ACCOUNT_PHONE` | Телефон аккаунта юзербота, `+<код страны><номер>`. Читает только `login.py` |
| `STATE_DIR` | `/var/lib/shaitan-bot` (**замените** `./var` из шаблона) |
| `LOG_LEVEL` | `INFO`. `DEBUG` пишет полный текст сообщений в stdout, включайте только ненадолго |
| `ADMIN_BOT_TOKEN` | Токен от BotFather |
| `NOTIFY_LEADS_CHAT_ID` | Маркированный id группы продаж (`-100...`) |
| `NOTIFY_ADMIN_CHAT_ID` | Маркированный id ops-чата; оставьте пустым, чтобы слать в группу продаж |

Параметры тонкой настройки (размер всплеска, порог тишины, время дайджеста и прочее) можно
оставить закомментированными. Их смысл описан в `docs/phase4-notifier-runbook.md`, раздел 3.
Любое изменение требует перезапуска сервиса.

Проверьте файл:

```bash
stat -c '%U:%G %a' /etc/shaitan-bot/bot.env     # ожидается root:shaitan 640
```

Не держите вторую копию секретов в `/opt/shaitan-bot/.env`. Сервис запускается из каталога с
кодом и прочитал бы и такой `.env`.

### Помощник для команд оператора

Каждая команда, которая трогает аккаунт или базу, должна выполняться от `shaitan` с загруженным
env-файлом. Добавьте эту функцию в админскую оболочку (например, в `~/.bashrc`):

```bash
shaitan() {
  sudo -u shaitan bash -c 'set -a; . /etc/shaitan-bot/bot.env; set +a; cd /opt/shaitan-bot && exec .venv/bin/python "$@"' _ "$@"
}
```

После этого `shaitan login.py`, `shaitan -m shaitan.cli ...` и `shaitan -m shaitan.main --check`
выполняются с боевыми настройками.

## 5. Одноразовый вход в аккаунт

Вход интерактивный и делается один раз, до первого запуска сервиса.

```bash
shaitan login.py
```

- Введите код, который Telegram пришлёт на аккаунт юзербота, и пароль 2FA, если спросит. Пароль
  нигде не сохраняется.
- При успехе скрипт выведет `Logged in: user_id=...`, путь к сессии и строку закреплённого
  устройства.

Проверьте файл сессии:

```bash
sudo stat -c '%U %a' /var/lib/shaitan-bot/shaitan.session    # ожидается shaitan 600
```

Файл сессии **и есть** вошедший аккаунт: любой, у кого он есть, может действовать от имени
юзербота. Никогда не копируйте его с сервера в незашифрованном виде.

В Telegram на аккаунте юзербота откройте **Настройки → Устройства**. Ожидается одна новая сессия
`Desktop / Windows 10 / 7.4.6 x64`. Эта идентичность закреплена намеренно; никогда её не меняйте.

## 6. Наполнение чатов и правил

```bash
# Отслеживаемые чаты (по одному). Никогда не добавляйте группу продаж или ops-чат.
shaitan -m shaitan.cli chats add <marked-id> --title "<название>" [--username <публичный-username>]
shaitan -m shaitan.cli chats list

# Ниши, их ключевые слова и стоп-слова
shaitan -m shaitan.cli niches add "<название ниши>"
shaitan -m shaitan.cli keywords add "<название ниши>" "<слово, слово* или точная фраза>"
shaitan -m shaitan.cli stopwords add "<шаблон>" --global          # или --niche "<название ниши>"

# Какой чат питает какую нишу
shaitan -m shaitan.cli niches map "<название ниши>" <marked-id>
shaitan -m shaitan.cli niches mappings

# Чаты, тихие по своей природе: поднимите или отключите порог тишины (по умолчанию 6 часов)
shaitan -m shaitan.cli chats silence <marked-id> <seconds|off|default>
```

Шаблон, начинающийся с `-`, пишется после `--`. Полный список команд —
`shaitan -m shaitan.cli --help`.

Сервис читает чаты и правила **при старте**. После любых изменений здесь перезапустите его
(`systemctl restart shaitan-bot`).

## 7. Предварительная проверка

```bash
shaitan -m shaitan.main --check; echo "exit=$?"
```

Ожидается: `exit=0` и строка лога `preflight ok chats=<n>`, где `n` больше 0. Проверяются
настройки, блокировка и база — без обращения к Telegram. Код выхода 2 называет отсутствующую или
неверную переменную либо чат-получатель, который заодно отслеживается.

## 8. Юнит systemd

Создайте `/etc/systemd/system/shaitan-bot.service` от root:

```ini
[Unit]
Description=Shaitan Bot (Telegram lead monitor)
Wants=network-online.target
After=network-online.target
# Never park the unit in "failed" because of repeated restarts.
StartLimitIntervalSec=0

[Service]
Type=simple
User=shaitan
Group=shaitan
WorkingDirectory=/opt/shaitan-bot
EnvironmentFile=/etc/shaitan-bot/bot.env
# Keep STATE_DIR in line with StateDirectory even if the env file says otherwise.
Environment=STATE_DIR=/var/lib/shaitan-bot
ExecStart=/opt/shaitan-bot/.venv/bin/python -m shaitan.main
StateDirectory=shaitan-bot
StateDirectoryMode=0750
UMask=0077

# Restart after crashes, a dead background task (exit 5) and a deaf client (exit 6).
Restart=always
RestartSec=10
# Do not loop on errors a restart cannot fix: 2 = bad configuration, 4 = session not authorized.
RestartPreventExitStatus=2 4

# SIGTERM drains cleanly: the in-flight card finishes and is recorded before exit.
KillSignal=SIGTERM
TimeoutStopSec=45

NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=full
ProtectHome=read-only

[Install]
WantedBy=multi-user.target
```

`ProtectHome=read-only` оставляет `/home/shaitan` видимым: там лежит Python для virtualenv
(uv ставит его в `~/.local/share/uv`). Не ставьте `ProtectHome=true`.

Что делает юнит:

- `Restart=always` перезапускает сервис после падения, после смерти фоновой задачи (код 5) и
  после «глухого» клиента (код 6).
- `RestartPreventExitStatus=2 4` не даёт крутиться по кругу на ошибках, которые перезапуск не
  исправит: 2 — неверная конфигурация, 4 — сессия не авторизована.
- `SIGTERM` останавливает чисто: отправляемая карточка доходит и записывается до выхода.

Проверьте и включите юнит:

```bash
systemd-analyze verify /etc/systemd/system/shaitan-bot.service
systemctl daemon-reload
systemctl enable --now shaitan-bot
systemctl status shaitan-bot --no-pager
```

Ожидается: `active (running)`, а в логе

```bash
journalctl -u shaitan-bot -n 50 --no-pager
```

строка `service ready chats=<n>`.

## 9. Smoke-тест

1. **Уведомление о старте.** Через несколько секунд в ops-чат (или в группу продаж, если
   ops-чата нет) приходит `🟢 Shaitan запущен · чатов <n> · неотправленных лидов <m>`. Это разом
   проверяет токен, id чатов и право бота писать. Вскоре после первого старта придёт и один
   ежедневный дайджест — пустой, если база пустая.
2. **Настоящий лид.** Со второго аккаунта напишите в отслеживаемый чат сообщение с одним из
   ключевых слов. Через несколько секунд в группе продаж появится карточка лида. Откройте её
   ссылку: она должна вести точно на это сообщение.
3. **Переживание перезагрузки.** Выполните `reboot`, а когда сервер поднимется:
   `systemctl is-active shaitan-bot` выводит `active`, и приходит новое уведомление о старте.

Если уведомление о старте не пришло:

| Что в `journalctl -u shaitan-bot` | Причина и что делать |
| --------------------------------- | -------------------- |
| CRITICAL `destination unusable` | Бота нет в чате, у него нет права писать или id неверный. Исправьте в Telegram; доставка возобновится сама |
| `destination chat id is also a monitored chat`, код 2 | Уберите этот чат из `chats list` или поменяйте `NOTIFY_*_CHAT_ID` |
| Имя переменной и код 2 | Исправьте `/etc/shaitan-bot/bot.env`, затем `systemctl restart shaitan-bot` |
| Код 4 | Сессия не авторизована. Остановите сервис и повторите раздел 5 |
| Ошибок нет вообще | Проверьте строку с `curl` из раздела 2 |

Затем пройдите живые проверки HC-P4-1…HC-P4-7 из `docs/phase4-notifier-runbook.md`, раздел 5,
и зафиксируйте результаты через `/gsd-verify-work 04`.

## 10. Повседневная работа

```bash
systemctl status shaitan-bot --no-pager          # работает ли сервис
journalctl -u shaitan-bot -f                     # лог в реальном времени
journalctl -u shaitan-bot --since "1 hour ago"   # лог за последний час
systemctl restart shaitan-bot                    # применить изменения настроек, правил или чатов
systemctl stop shaitan-bot                       # чистая остановка (код 0, без перезапуска)
```

На уровне `INFO` в логах никогда нет текста сообщений. Ограничьте размер journald, чтобы логи не
росли бесконечно, например `SystemMaxUse=500M` в `/etc/systemd/journald.conf`, затем
`systemctl restart systemd-journald`.

Полезные запросы только на чтение (от root или `shaitan`):

```bash
DB=/var/lib/shaitan-bot/shaitan.db
sqlite3 "file:$DB?mode=ro" "SELECT count(*) FROM leads WHERE tg_notified_at IS NULL;"   # недоставленные лиды
sqlite3 "file:$DB?mode=ro" "SELECT chat_id, silent_since, alerted_at FROM silence_alerts;" # открытые алерты тишины
```

### Коды выхода

| Код | Значение | Что делает systemd |
| --- | -------- | ------------------ |
| 0 | Чистая остановка | Перезапускает, если вы не выполняли `systemctl stop` |
| 2 | Неверная конфигурация или чат-получатель, который заодно отслеживается | **Не** перезапускает. Исправьте и выполните `systemctl restart` |
| 3 | Блокировка экземпляра занята (работает другая копия или `login.py`) | Перезапускает через 10 с |
| 4 | Сессия не авторизована | **Не** перезапускает. Повторите раздел 5 |
| 5 | Умерла фоновая задача (worker, notifier, монитор тишины, дайджест, watchdog) | Перезапускает. Если повторяется, сохраните строки `task failed name=...` для баг-репорта |
| 6 | «Глухой» клиент: нет успешной пробы в течение `HEARTBEAT_DEAF_AFTER_S` | Перезапускает. Проверьте сеть и активные сессии аккаунта |

Перезапуск никогда не теряет лид: недоставленный лид остаётся в базе и отправляется после
перезапуска.

## 11. Обновление

```bash
systemctl stop shaitan-bot
cp /var/lib/shaitan-bot/shaitan.db /var/lib/shaitan-bot/shaitan.db.bak-$(date +%Y%m%d%H%M)

sudo -iu shaitan
cd /opt/shaitan-bot
git rev-parse --short HEAD          # запишите текущий коммит для отката
git fetch
git checkout <новая-ветка-или-тег>
uv sync --frozen && uv run pytest -q -rs && uv sync --frozen --no-dev
exit

shaitan -m shaitan.main --check; echo "exit=$?"
systemctl start shaitan-bot
journalctl -u shaitan-bot -n 50 --no-pager
```

Делайте резервную копию при остановленном сервисе, чтобы копия была целостной. Если новая версия
добавляет обязательные настройки, `--check` их назовёт; сначала добавьте их в
`/etc/shaitan-bot/bot.env`. Схема базы мигрирует автоматически при старте.

## 12. Откат

```bash
systemctl stop shaitan-bot
sudo -iu shaitan bash -c 'cd /opt/shaitan-bot && git checkout <предыдущий-коммит> && uv sync --frozen --no-dev'
# Только если новая версия мигрировала схему (старый код тогда отказывается стартовать с
# "database user_version N is newer than supported M"): восстановите копию, снятую до обновления.
sudo -u shaitan cp /var/lib/shaitan-bot/shaitan.db.bak-<метка> /var/lib/shaitan-bot/shaitan.db
systemctl start shaitan-bot
```

Восстановление копии теряет лиды, записанные после обновления. Если они важны, сначала выгрузите
их: `sqlite3 "file:$DB?mode=ro" ".mode csv" "SELECT * FROM leads;" > leads.csv`.

## 13. Резервные копии и безопасность

- **Резервируйте** `/etc/shaitan-bot/bot.env`, `/var/lib/shaitan-bot/shaitan.session` и копию
  `/var/lib/shaitan-bot/shaitan.db`, снятую при остановленном сервисе. Шифруйте резервные копии:
  сессия — это вошедший аккаунт, а env-файл хранит токены.
- **Никогда** не коммитьте, не вставляйте и не пересылайте `bot.env` или файл сессии.
  `git status` в `/opt/shaitan-bot` должен оставаться чистым.
- **Если утекла сессия**, завершите её в Telegram (Настройки → Устройства) на аккаунте юзербота,
  затем повторите раздел 5. **Если утёк токен бота**, выполните `/revoke` в @BotFather, затем
  впишите новый токен в `bot.env` и перезапустите сервис.
- **Юзербот только читает.** Сервис лишь читает отслеживаемые чаты. Он никогда не пишет, не
  ставит реакции, не вступает в чаты и не отмечает сообщения прочитанными. Не добавляйте
  инструменты, которые это делают.
