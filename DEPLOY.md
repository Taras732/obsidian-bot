# Obsidian Bot — деплой на node-auto

Перенесення з ПК (Windows + .venv + Startup-ярлик) на home-lab сервер `node-auto` у Docker, поряд з Paperclip і OpenClaw.

## Передумови (вже виконано)

- node-auto: Debian 13, Docker, USER `taras` UID=1000
- Vault примонтований на хості: `/home/taras/vault/`, синхронізується з GitHub `Taras732/Obsidian` (HTTPS+PAT у remote URL)
- Paperclip працює — підтверджує, що bind mount + USER_UID=1000 + git push з контейнера через PAT в URL **уже робочий патерн**

## Архітектура

```
┌──────────────────────────────┐         ┌────────────────────────┐
│  Telegram (api.telegram.org) │ ◀────── │  obsidian-bot (Docker) │
└──────────────────────────────┘  long-  │  /home/bot/vault       │
                                  poll   │  (= /home/taras/vault) │
┌──────────────────────────────┐         │                        │
│  api.anthropic.com           │ ◀────── │  git add/commit/push   │
└──────────────────────────────┘         └────────────┬───────────┘
                                                      │ git push
                                                      ▼
                                         GitHub Taras732/Obsidian
                                                      │
                                                      ▼
                                         Win Obsidian Git plugin
                                         (auto-pull on start, 10min)
```

Один авторитет git: GitHub. Бот пушить на ту ж main, що і Win/Paperclip — `pull --rebase` всередині `git_sync.commit_and_push` уже є.

## Чек-ліст міграції

### Крок 1 — підготовка коду на ПК (вже зроблено)

Файли в `D:\Dev\obsidian_bot\`:
- [Dockerfile](Dockerfile)
- [docker-compose.yml](docker-compose.yml)
- [.dockerignore](.dockerignore)
- [.env.server.example](.env.server.example)
- [requirements.txt](requirements.txt) (синхронізовано з `telegram_bot/requirements.txt`)
- [telegram_bot/failed_queue.py](telegram_bot/failed_queue.py) — `FAILED_QUEUE_FILE` env var

Закомітити на GitHub (новий репо для бота, або просто scp на сервер — на твій вибір).

### Крок 2 — копіювання на node-auto

Варіант A (простий, без git): **scp**
```bash
# З Windows PowerShell
scp -r D:/Dev/obsidian_bot taras@node-auto.taild0f8c9.ts.net:/home/taras/docker/
```

Варіант Б (правильніший): окремий git repo `obsidian-bot`, git clone на сервері. Робити пізніше.

### Крок 3 — налаштування `.env` на сервері

```bash
ssh taras@node-auto.taild0f8c9.ts.net
cd /home/taras/docker/obsidian_bot
cp .env.server.example .env
nano .env  # вписати TELEGRAM_BOT_TOKEN, TELEGRAM_OWNER_ID, ANTHROPIC_API_KEY
chmod 600 .env
```

Значення взяти зі старого `.env` на ПК: `D:\Dev\obsidian_bot\telegram_bot\.env`.

### Крок 4 — перевірка vault git config (один раз)

```bash
cd /home/taras/vault
git remote -v   # очікую: origin https://Taras732:TOKEN@github.com/Taras732/Obsidian.git
git config user.email   # Paperclip-агенти; для бота email перевизначається через GIT_AUTHOR_EMAIL у compose
git status      # має бути clean
```

Якщо `safe.directory` ще не виставлено для UID=1000:
```bash
sudo -u taras git config --global --add safe.directory /home/taras/vault
```

### Крок 5 — перенесення стану черги (опціонально)

Якщо у failed_queue є невідправлені повідомлення (`get /queue` у боті покаже):

```bash
# На сервері створити volume і скопіювати файл
docker volume create obsidian-bot-state
docker run --rm -v obsidian-bot-state:/state -v /tmp:/host alpine \
    sh -c "cp /host/failed_queue.json /state/failed_queue.json && chown 1000:1000 /state/failed_queue.json"
```

Перед цим — `scp D:/Dev/obsidian_bot/telegram_bot/failed_queue.json taras@node-auto:/tmp/`

Якщо черга порожня — пропустити крок.

### Крок 6 — ЗУПИНИТИ локальний інстанс на ПК

**Критично:** Telegram дозволяє тільки одного long-polling клієнта. Два інстанси = постійні `Conflict: terminated by other getUpdates`.

На Windows:
```powershell
# Знайти і вбити процес
Get-Process python | Where-Object { $_.Path -like "*obsidian_bot*" } | Stop-Process

# Прибрати з автостарту (Win+R → shell:startup → видалити "start_bot - Ярлик.lnk")
explorer shell:startup
```

### Крок 7 — запуск на сервері

```bash
cd /home/taras/docker/obsidian_bot
docker compose up -d --build
docker compose logs -f
```

Очікую в логах:
```
Bot starting... Owner ID: <твій ID>
Vault path: /home/bot/vault
Auto-retry loop started
```

### Крок 8 — димова перевірка

У Telegram до бота:
1. `/start` → відповідь з командами
2. `/status` → vault path = `/home/bot/vault`, останні коміти видно
3. Надіслати текст "тест деплой 2026-05-03" → нотатка створюється у `00_Inbox/`, git sync OK
4. Перевірити на Windows у VS Code через 10-30 секунд (Obsidian Git plugin auto-pull): нотатка з'явилась
5. Надіслати фото → класифікується, зберігається
6. Надіслати посилання (YouTube/web) → витягнення працює (yt-dlp + ffmpeg)

### Крок 9 — оновлення memory + commit

Після успішного запуску:
- Оновити `MEMORY.md` (Home Lab секція) — додати obsidian-bot контейнер
- Закомітити зміни коду в `D:\Dev\obsidian_bot\`

## Rollback

Якщо щось зламалось — відкотитись на локальний:
```bash
# На сервері
docker compose down
```
```powershell
# На Windows — повернути ярлик у shell:startup і запустити
D:\Dev\obsidian_bot\start_bot.bat
```

## Оновлення коду після правок

```bash
# scp/git pull нової версії
cd /home/taras/docker/obsidian_bot
docker compose up -d --build
```

State у named volume `obsidian-bot-state` зберігається між rebuild.

## Diagnostics

```bash
# Логи
docker compose logs --tail=200 -f obsidian-bot

# Зайти в контейнер
docker compose exec obsidian-bot bash
# Перевірити vault видно і має .git
ls -la /home/bot/vault/.git
# Перевірити git працює з-під bot user
git -C /home/bot/vault log --oneline -5

# Перевірити стан черги
docker compose exec obsidian-bot cat /var/lib/obsidian-bot/failed_queue.json
```
