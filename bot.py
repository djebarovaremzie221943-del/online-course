from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import json
import logging
import os
import sqlite3
import time
from contextlib import asynccontextmanager, contextmanager, suppress
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    MenuButtonCommands,
    MenuButtonWebApp,
    Message,
    ReplyKeyboardMarkup,
    WebAppInfo,
)
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID_RAW = os.getenv("ADMIN_ID", "").strip()
ADMIN_ID: int | None = int(ADMIN_ID_RAW) if ADMIN_ID_RAW.isdigit() else None
DATABASE_PATH = os.getenv("DATABASE_PATH", "/var/data/academy.sqlite3")
CURRENCY = os.getenv("CURRENCY", "UZS").strip() or "UZS"
INIT_DATA_MAX_AGE_SECONDS = 60 * 60 * 24  # Telegram Mini App data is accepted for 24 hours.

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("online_academy")

bot: Bot | None = None
polling_task: asyncio.Task[None] | None = None
router = Router()
dp = Dispatcher()
dp.include_router(router)


def webapp_url() -> str | None:
    value = (os.getenv("WEBAPP_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").strip()
    if not value:
        return None
    value = value.rstrip("/")
    return value if value.startswith("https://") else None


def is_admin(user_id: int) -> bool:
    return ADMIN_ID is not None and user_id == ADMIN_ID


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

@contextmanager
def db_connection():
    path = Path(DATABASE_PATH)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except PermissionError as exc:
        raise RuntimeError(
            f"Нет доступа на запись в каталог базы данных: {path.parent}. "
            "На Render подключите Persistent Disk к этому Web Service с Mount Path "
            "`/var/data` и задайте DATABASE_PATH=/var/data/academy.sqlite3. "
            "Проверьте, что render.yaml находится в корне репозитория и сервис "
            "создан/обновлён через Blueprint, либо добавьте диск вручную в Settings → Disks."
        ) from exc
    if not os.access(path.parent, os.W_OK):
        raise RuntimeError(
            f"Каталог базы данных недоступен для записи: {path.parent}. "
            "Проверьте Mount Path подключённого Render Persistent Disk и переменную DATABASE_PATH."
        )
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    with db_connection() as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT NOT NULL DEFAULT '',
                last_name TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS courses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                description TEXT NOT NULL,
                price INTEGER NOT NULL DEFAULT 0 CHECK(price >= 0),
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS lessons (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                course_id INTEGER NOT NULL REFERENCES courses(id) ON DELETE CASCADE,
                title TEXT NOT NULL,
                content TEXT NOT NULL,
                position INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS enrollments (
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                course_id INTEGER NOT NULL REFERENCES courses(id) ON DELETE CASCADE,
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK(status IN ('pending', 'active', 'rejected')),
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY(user_id, course_id)
            );

            CREATE TABLE IF NOT EXISTS lesson_progress (
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                lesson_id INTEGER NOT NULL REFERENCES lessons(id) ON DELETE CASCADE,
                completed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY(user_id, lesson_id)
            );

            CREATE TABLE IF NOT EXISTS support_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                message TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE INDEX IF NOT EXISTS idx_lessons_course ON lessons(course_id, position);
            CREATE INDEX IF NOT EXISTS idx_enrollments_status ON enrollments(status);
            CREATE INDEX IF NOT EXISTS idx_progress_user ON lesson_progress(user_id);
            """
        )


def save_user(user: Any) -> None:
    with db_connection() as conn:
        conn.execute(
            """
            INSERT INTO users(id, username, first_name, last_name)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                username = excluded.username,
                first_name = excluded.first_name,
                last_name = excluded.last_name,
                updated_at = CURRENT_TIMESTAMP
            """,
            (
                int(user.id),
                getattr(user, "username", None),
                getattr(user, "first_name", "") or "",
                getattr(user, "last_name", "") or "",
            ),
        )


def money_text(amount: int) -> str:
    return "Бесплатно" if amount == 0 else f"{amount:,} {CURRENCY}".replace(",", " ")


# ---------------------------------------------------------------------------
# Telegram Mini App authentication (official Telegram initData HMAC check)
# ---------------------------------------------------------------------------

def validate_init_data(raw_init_data: str) -> dict[str, Any]:
    if not BOT_TOKEN:
        raise HTTPException(status_code=503, detail="Бот ещё не настроен")
    if not raw_init_data or len(raw_init_data) > 20_000:
        raise HTTPException(status_code=401, detail="Откройте приложение через Telegram")

    try:
        pairs = parse_qsl(raw_init_data, keep_blank_values=True, strict_parsing=True)
        if len({key for key, _ in pairs}) != len(pairs):
            raise ValueError("Duplicate initData keys")
        data = dict(pairs)
        received_hash = data.pop("hash", None)
        if not received_hash:
            raise ValueError("Missing hash")

        check_string = "\n".join(f"{key}={value}" for key, value in sorted(data.items()))
        secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode("utf-8"), hashlib.sha256).digest()
        calculated_hash = hmac.new(secret_key, check_string.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calculated_hash, received_hash):
            raise ValueError("Invalid initData signature")

        auth_date = int(data.get("auth_date", "0"))
        now = int(time.time())
        if auth_date <= 0 or auth_date > now + 60 or now - auth_date > INIT_DATA_MAX_AGE_SECONDS:
            raise ValueError("Expired initData")

        user_data = json.loads(data.get("user", "{}"))
        if not isinstance(user_data, dict) or not isinstance(user_data.get("id"), int):
            raise ValueError("Missing Telegram user")
        return user_data
    except HTTPException:
        raise
    except Exception as exc:
        logger.info("Mini App authentication failed: %s", exc)
        raise HTTPException(status_code=401, detail="Не удалось подтвердить Telegram-пользователя") from exc


async def telegram_user(
    request: Request,
    x_telegram_init_data: str | None = Header(default=None, alias="X-Telegram-Init-Data"),
) -> dict[str, Any]:
    return validate_init_data(x_telegram_init_data or "")


# ---------------------------------------------------------------------------
# Mini App page
# ---------------------------------------------------------------------------

MINI_APP_HTML = r'''<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover" />
  <meta name="theme-color" content="#101827" />
  <title>Учебная платформа</title>
  <script src="https://telegram.org/js/telegram-web-app.js"></script>
  <style>
    :root { color-scheme: light; --bg:#f3f6fb; --card:#fff; --ink:#152238; --muted:#718096; --accent:#536dfe; --line:#e8edf5; --green:#12966b; }
    * { box-sizing:border-box; }
    body { margin:0; background:var(--bg); color:var(--ink); font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif; }
    .shell { max-width:760px; min-height:100vh; margin:0 auto; padding:20px 16px calc(34px + env(safe-area-inset-bottom)); }
    .hero { padding:23px; border-radius:24px; color:white; background:linear-gradient(135deg,#17263f,#354f91 68%,#637bff); box-shadow:0 12px 30px #283c7026; }
    .eyebrow { opacity:.75; font-size:12px; letter-spacing:1.5px; text-transform:uppercase; }
    h1 { margin:7px 0 5px; font-size:25px; line-height:1.2; }
    .hero p { margin:0; opacity:.82; }
    .tabs { display:flex; gap:8px; margin:18px 0; overflow:auto; }
    .tab { border:0; border-radius:13px; padding:10px 15px; background:#e7ecf7; color:#526078; font-weight:650; white-space:nowrap; }
    .tab.active { background:#202f50; color:white; }
    .section-title { margin:18px 2px 10px; font-size:18px; }
    .card { background:var(--card); border:1px solid var(--line); border-radius:18px; padding:17px; margin:11px 0; box-shadow:0 5px 16px #24375c08; }
    .card h3 { margin:0 0 6px; font-size:17px; }
    .muted { color:var(--muted); }
    .meta { display:flex; flex-wrap:wrap; gap:8px; margin:11px 0; }
    .pill { padding:5px 9px; border-radius:99px; background:#eef2ff; color:#4d5fbd; font-size:12px; font-weight:650; }
    .pill.green { background:#e6f7f0; color:#087e5b; }
    button.action { border:0; border-radius:12px; padding:11px 15px; font-weight:700; background:var(--accent); color:white; cursor:pointer; }
    button.secondary { background:#edf1f8; color:#273753; }
    button:disabled { opacity:.55; cursor:default; }
    .row { display:flex; gap:10px; align-items:center; justify-content:space-between; }
    .lesson { padding:12px 0; border-top:1px solid var(--line); }
    .lesson:first-child { border-top:0; }
    .lesson button { flex-shrink:0; }
    .content { white-space:pre-wrap; overflow-wrap:anywhere; margin:12px 0; }
    .empty { text-align:center; padding:28px 15px; color:var(--muted); }
    .notice { margin:12px 0; padding:12px 14px; border-radius:13px; background:#fff6df; color:#79561b; }
    .error { background:#fff0f0; color:#a33131; }
    .progress { height:8px; background:#e9edf5; border-radius:99px; overflow:hidden; margin:9px 0; }
    .progress span { display:block; height:100%; background:var(--green); border-radius:99px; }
    .back { margin-bottom:12px; }
    textarea.field { width:100%; min-height:92px; resize:vertical; padding:12px; margin:8px 0 10px; border:1px solid var(--line); border-radius:12px; font:inherit; color:var(--ink); background:#fbfcff; }
    .footer { text-align:center; color:#9aa5b5; font-size:12px; margin-top:28px; }
  </style>
</head>
<body>
  <main class="shell">
    <section class="hero">
      <div class="eyebrow">Ваше пространство знаний</div>
      <h1>Учитесь в своём темпе ✨</h1>
      <p id="welcome">Курсы, уроки и ваш прогресс в одном месте.</p>
    </section>
    <nav class="tabs" aria-label="Разделы">
      <button class="tab active" data-tab="catalog" onclick="showTab('catalog')">📚 Курсы</button>
      <button class="tab" data-tab="mine" onclick="showTab('mine')">🎓 Моё обучение</button>
      <button class="tab" data-tab="profile" onclick="showTab('profile')">👤 Профиль</button>
    </nav>
    <div id="notice"></div>
    <section id="view"><div class="empty">Загружаем учебную платформу…</div></section>
    <div class="footer">Онлайн-академия · Учитесь с удовольствием</div>
  </main>
<script>
  const tg = window.Telegram && window.Telegram.WebApp ? window.Telegram.WebApp : null;
  if (tg) { tg.ready(); tg.expand(); }
  let state = { user:null, courses:[], mine:[], is_admin:false };
  let currentTab = 'catalog';
  const view = document.getElementById('view');
  const notice = document.getElementById('notice');
  const esc = (s) => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const api = async (path, options={}) => {
    const response = await fetch(path, {
      ...options,
      headers: { 'Content-Type':'application/json', 'X-Telegram-Init-Data': tg ? tg.initData : '', ...(options.headers || {}) }
    });
    let data = {};
    try { data = await response.json(); } catch (_) {}
    if (!response.ok) throw new Error(data.detail || 'Не удалось выполнить запрос');
    return data;
  };
  function message(text, bad=false) {
    notice.innerHTML = text ? `<div class="notice ${bad?'error':''}">${esc(text)}</div>` : '';
  }
  function showTab(tab) {
    currentTab = tab;
    document.querySelectorAll('.tab').forEach(el => el.classList.toggle('active', el.dataset.tab === tab));
    render();
  }
  function courseCard(c, mine=false) {
    const status = c.enrollment_status;
    let statusLabel = status === 'active' ? '<span class="pill green">Вы записаны</span>' : status === 'pending' ? '<span class="pill">Заявка на рассмотрении</span>' : '';
    const count = Number(c.lessons_count || 0);
    return `<article class="card">
      <h3>${esc(c.title)}</h3><div class="muted">${esc(c.description)}</div>
      <div class="meta"><span class="pill">${count} урок(ов)</span><span class="pill">${esc(c.price_text)}</span>${statusLabel}</div>
      <button class="action" onclick="openCourse(${Number(c.id)})">${mine ? 'Продолжить обучение' : 'Подробнее'}</button>
    </article>`;
  }
  function render() {
    message('');
    if (currentTab === 'catalog') {
      view.innerHTML = `<h2 class="section-title">Каталог курсов</h2>` + (state.courses.length ? state.courses.map(c=>courseCard(c)).join('') : '<div class="card empty">Пока нет опубликованных курсов. Загляните позже!</div>');
    } else if (currentTab === 'mine') {
      view.innerHTML = `<h2 class="section-title">Моё обучение</h2>` + (state.mine.length ? state.mine.map(c=>courseCard(c,true)).join('') : '<div class="card empty">Вы пока не записаны на курсы. Выберите подходящий курс в каталоге.</div>');
    } else {
      const completed = state.mine.reduce((n,c)=>n+Number(c.completed_count||0),0);
      const total = state.mine.reduce((n,c)=>n+Number(c.lessons_count||0),0);
      view.innerHTML = `<h2 class="section-title">Личный кабинет</h2><div class="card"><h3>${esc([state.user?.first_name,state.user?.last_name].filter(Boolean).join(' ') || 'Ученик')}</h3><div class="muted">${state.user?.username ? '@'+esc(state.user.username) : 'Участник учебной платформы'}</div><div class="meta"><span class="pill">Курсов: ${state.mine.length}</span><span class="pill green">Уроков пройдено: ${completed}</span></div><div class="muted">Общий прогресс по вашим курсам</div><div class="progress"><span style="width:${total ? Math.min(100,Math.round(completed/total*100)) : 0}%"></span></div><b>${total ? Math.round(completed/total*100) : 0}%</b></div><div class="card"><h3>Нужна помощь?</h3><div class="muted">Напишите нам, и администратор ответит в Telegram.</div><textarea class="field" id="supportText" maxlength="1500" placeholder="Ваш вопрос…"></textarea><button class="action" onclick="sendSupport()">Отправить вопрос</button></div>` + (state.is_admin ? '<div class="card"><b>Вы администратор.</b><div class="muted">Управление курсами и учениками доступно через команду /admin в боте.</div></div>' : '');
    }
  }
  async function openCourse(id) {
    view.innerHTML = '<div class="empty">Загружаем курс…</div>';
    try {
      const c = await api('/api/course/'+id);
      const enrolled = c.enrollment_status === 'active';
      let action = '';
      if (enrolled) action = `<div class="pill green">Вы записаны на курс</div>`;
      else if (c.enrollment_status === 'pending') action = `<div class="notice">Заявка уже отправлена. Администратор свяжется с вами после проверки.</div>`;
      else action = `<button class="action" onclick="enroll(${Number(c.id)})">Записаться · ${esc(c.price_text)}</button>`;
      let lessons = '';
      if (enrolled) {
        lessons = `<h3 class="section-title">Программа обучения</h3>` + (c.lessons.length ? c.lessons.map(l=>`<div class="lesson row"><div><b>${Number(l.position)}. ${esc(l.title)}</b><div class="muted">${l.is_completed?'Урок пройден':'Материал урока'}</div></div><button class="action secondary" onclick="openLesson(${Number(l.id)})">${l.is_completed?'Повторить':'Открыть'}</button></div>`).join('') : '<div class="empty">Уроки пока не добавлены.</div>');
        lessons += `<div class="meta"><span class="pill green">Пройдено ${c.completed_count} из ${c.lessons_count}</span></div><div class="progress"><span style="width:${c.lessons_count?Math.round(c.completed_count/c.lessons_count*100):0}%"></span></div>`;
      }
      view.innerHTML = `<button class="action secondary back" onclick="showTab('${currentTab}')">← Назад</button><article class="card"><h2>${esc(c.title)}</h2><div class="content">${esc(c.description)}</div><div class="meta"><span class="pill">${c.lessons_count} урок(ов)</span><span class="pill">${esc(c.price_text)}</span></div>${action}</article>${lessons}`;
    } catch(e) { message(e.message,true); view.innerHTML='<div class="empty">Не удалось открыть курс.</div>'; }
  }
  async function enroll(id) {
    try {
      const r = await api('/api/enroll',{method:'POST',body:JSON.stringify({course_id:id})});
      message(r.status === 'active' ? 'Вы успешно записались на бесплатный курс!' : 'Заявка отправлена администратору.');
      await refresh();
      await openCourse(id);
    } catch(e) { message(e.message,true); }
  }
  async function openLesson(id) {
    try {
      const l = await api('/api/lesson/'+id);
      view.innerHTML = `<button class="action secondary back" onclick="openCourse(${Number(l.course_id)})">← К программе курса</button><article class="card"><div class="eyebrow" style="color:#718096">УРОК ${Number(l.position)}</div><h2>${esc(l.title)}</h2><div class="content">${esc(l.content)}</div>${l.is_completed ? '<div class="pill green">Урок завершён</div>' : `<button class="action" onclick="completeLesson(${Number(l.id)},${Number(l.course_id)})">✓ Отметить как пройденный</button>`}</article>`;
    } catch(e) { message(e.message,true); }
  }
  async function completeLesson(lessonId, courseId) {
    try { await api('/api/lesson/'+lessonId+'/complete',{method:'POST',body:'{}'}); message('Прогресс сохранён! Отличная работа 🎉'); await refresh(); await openCourse(courseId); }
    catch(e) { message(e.message,true); }
  }
  async function sendSupport() {
    const field = document.getElementById('supportText');
    const text = field ? field.value.trim() : '';
    if (text.length < 2) { message('Напишите вопрос чуть подробнее.', true); return; }
    try { await api('/api/support', {method:'POST', body:JSON.stringify({message:text})}); field.value=''; message('Ваш вопрос отправлен администратору.'); }
    catch(e) { message(e.message, true); }
  }
  async function refresh() {
    const data = await api('/api/bootstrap');
    state = data;
    document.getElementById('welcome').textContent = state.user?.first_name ? `Рады видеть вас, ${state.user.first_name}! Продолжайте двигаться к своей цели.` : 'Курсы, уроки и ваш прогресс в одном месте.';
    render();
  }
  async function boot() {
    if (!tg || !tg.initData) {
      view.innerHTML = '<div class="card empty"><h3>Откройте Mini App через Telegram</h3><p>Для входа в учебную платформу запустите приложение кнопкой в чате с ботом.</p></div>';
      return;
    }
    try { await refresh(); }
    catch(e) { view.innerHTML = `<div class="card empty"><h3>Не удалось войти</h3><p>${esc(e.message)}</p><p>Закройте приложение и откройте его снова через Telegram.</p></div>`; }
  }
  boot();
</script>
</body>
</html>'''


# ---------------------------------------------------------------------------
# FastAPI endpoints used by the Mini App
# ---------------------------------------------------------------------------

class EnrollRequest(BaseModel):
    course_id: int = Field(gt=0)


class SupportRequest(BaseModel):
    message: str = Field(min_length=2, max_length=1500)




@asynccontextmanager
async def lifespan(app):
    global bot, polling_task, ADMIN_ID, BOT_TOKEN

    BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
    admin_text = os.getenv("ADMIN_ID", "").strip()
    if not BOT_TOKEN:
        raise RuntimeError("Не задана переменная окружения BOT_TOKEN")
    if not admin_text.isdigit():
        raise RuntimeError("Не задана корректная переменная окружения ADMIN_ID (числовой Telegram ID)")
    ADMIN_ID = int(admin_text)

    init_db()
    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))

    commands = [
        BotCommand(command="start", description="Открыть главное меню"),
        BotCommand(command="courses", description="Каталог курсов"),
        BotCommand(command="mycourses", description="Мои курсы"),
        BotCommand(command="app", description="Открыть Mini App"),
        BotCommand(command="profile", description="Мой профиль"),
        BotCommand(command="support", description="Связаться с поддержкой"),
        BotCommand(command="cancel", description="Отменить текущее действие"),
        BotCommand(command="id", description="Показать мой Telegram ID"),
        BotCommand(command="admin", description="Панель администратора"),
    ]
    try:
        await asyncio.wait_for(bot.set_my_commands(commands), timeout=15)
        url = webapp_url()
        if url:
            await asyncio.wait_for(
                bot.set_chat_menu_button(menu_button=MenuButtonWebApp(text="Учебная платформа", web_app=WebAppInfo(url=url))),
                timeout=15,
            )
        else:
            await asyncio.wait_for(bot.set_chat_menu_button(menu_button=MenuButtonCommands()), timeout=15)
    except Exception:
        logger.exception("Не удалось обновить меню Telegram; бот продолжит запуск")

    # A token may have been used with webhooks before. Remove the webhook without
    # discarding queued updates so long polling can start reliably.
    try:
        await asyncio.wait_for(bot.delete_webhook(drop_pending_updates=False), timeout=15)
    except Exception:
        logger.exception("Не удалось удалить старый webhook перед запуском polling")

    polling_task = asyncio.create_task(
        dp.start_polling(
            bot,
            allowed_updates=dp.resolve_used_update_types(),
            handle_signals=False,
            close_bot_session=False,
            tasks_shutdown_timeout=15,
        ),
        name="telegram-polling",
    )
    logger.info("Telegram bot and Mini App server started")
    try:
        yield
    finally:
        if polling_task and not polling_task.done():
            with suppress(Exception):
                await dp.stop_polling()
            polling_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await polling_task
        if bot:
            await bot.session.close()
        bot = None
        polling_task = None
        logger.info("Application stopped")


app = FastAPI(title="Online Academy Telegram Mini App", lifespan=lifespan)


@app.get("/", response_class=HTMLResponse)
async def mini_app_page():
    return HTMLResponse(MINI_APP_HTML)


@app.get("/health")
async def health():
    polling_ok = polling_task is not None and not polling_task.done()
    if bot is None or not polling_ok:
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=503, content={"status": "degraded", "service": "online-academy", "polling": polling_ok})
    return {"status": "ok", "service": "online-academy", "polling": True}


@app.get("/api/bootstrap")
async def api_bootstrap(user: dict[str, Any] = Depends(telegram_user)):
    save_user_from_dict(user)
    user_id = int(user["id"])
    with db_connection() as conn:
        courses = conn.execute(
            """
            SELECT c.id, c.title, c.description, c.price,
                   (SELECT COUNT(*) FROM lessons l WHERE l.course_id=c.id) AS lessons_count,
                   e.status AS enrollment_status
            FROM courses c
            LEFT JOIN enrollments e ON e.course_id=c.id AND e.user_id=?
            WHERE c.is_active=1
            ORDER BY c.id DESC
            """,
            (user_id,),
        ).fetchall()
        mine = conn.execute(
            """
            SELECT c.id, c.title, c.description, c.price, e.status AS enrollment_status,
                   (SELECT COUNT(*) FROM lessons l WHERE l.course_id=c.id) AS lessons_count,
                   (SELECT COUNT(*) FROM lesson_progress p JOIN lessons l ON l.id=p.lesson_id
                    WHERE p.user_id=? AND l.course_id=c.id) AS completed_count
            FROM enrollments e JOIN courses c ON c.id=e.course_id
            WHERE e.user_id=? AND e.status IN ('active','pending')
            ORDER BY e.updated_at DESC
            """,
            (user_id, user_id),
        ).fetchall()
    return {
        "user": {"id": user_id, "username": user.get("username"), "first_name": user.get("first_name", ""), "last_name": user.get("last_name", "")},
        "courses": [course_for_api(row) for row in courses],
        "mine": [course_for_api(row) for row in mine],
        "is_admin": is_admin(user_id),
    }


def save_user_from_dict(user: dict[str, Any]) -> None:
    class UserData:
        id = int(user["id"])
        username = user.get("username")
        first_name = user.get("first_name", "")
        last_name = user.get("last_name", "")
    save_user(UserData)


def course_for_api(row: sqlite3.Row) -> dict[str, Any]:
    result = dict(row)
    result["price_text"] = money_text(int(result.pop("price", 0)))
    result["lessons_count"] = int(result.get("lessons_count") or 0)
    result["completed_count"] = int(result.get("completed_count") or 0)
    return result


@app.get("/api/course/{course_id}")
async def api_course(course_id: int, user: dict[str, Any] = Depends(telegram_user)):
    user_id = int(user["id"])
    with db_connection() as conn:
        course = conn.execute(
            """
            SELECT c.*, e.status AS enrollment_status,
                   (SELECT COUNT(*) FROM lessons l WHERE l.course_id=c.id) AS lessons_count,
                   (SELECT COUNT(*) FROM lesson_progress p JOIN lessons l ON l.id=p.lesson_id
                    WHERE p.user_id=? AND l.course_id=c.id) AS completed_count
            FROM courses c LEFT JOIN enrollments e ON e.course_id=c.id AND e.user_id=?
            WHERE c.id=? AND c.is_active=1
            """,
            (user_id, user_id, course_id),
        ).fetchone()
        if not course:
            raise HTTPException(status_code=404, detail="Курс не найден")
        result = course_for_api(course)
        lessons = []
        if result.get("enrollment_status") == "active":
            lessons = conn.execute(
                """
                SELECT l.id, l.title, l.position,
                       CASE WHEN p.lesson_id IS NULL THEN 0 ELSE 1 END AS is_completed
                FROM lessons l LEFT JOIN lesson_progress p
                    ON p.lesson_id=l.id AND p.user_id=?
                WHERE l.course_id=? ORDER BY l.position, l.id
                """,
                (user_id, course_id),
            ).fetchall()
        result["lessons"] = [dict(row) for row in lessons]
        result["lessons_count"] = int(result.get("lessons_count") or 0)
        result["completed_count"] = int(result.get("completed_count") or 0)
        return result


@app.post("/api/enroll")
async def api_enroll(payload: EnrollRequest, user: dict[str, Any] = Depends(telegram_user)):
    user_id = int(user["id"])
    save_user_from_dict(user)
    with db_connection() as conn:
        course = conn.execute("SELECT id, price, title FROM courses WHERE id=? AND is_active=1", (payload.course_id,)).fetchone()
        if not course:
            raise HTTPException(status_code=404, detail="Курс не найден")
        existing = conn.execute("SELECT status FROM enrollments WHERE user_id=? AND course_id=?", (user_id, payload.course_id)).fetchone()
        if existing and existing["status"] == "active":
            return {"status": "active", "message": "Вы уже записаны на этот курс"}
        if existing and existing["status"] == "pending":
            return {"status": "pending", "message": "Заявка уже рассматривается"}
        status = "active" if int(course["price"]) == 0 else "pending"
        conn.execute(
            """
            INSERT INTO enrollments(user_id, course_id, status) VALUES(?,?,?)
            ON CONFLICT(user_id, course_id) DO UPDATE SET status=excluded.status, updated_at=CURRENT_TIMESTAMP
            """,
            (user_id, payload.course_id, status),
        )
    if status == "pending" and bot and ADMIN_ID:
        try:
            person = html.escape(user.get("first_name", "") or "Ученик")
            await bot.send_message(
                ADMIN_ID,
                f"📝 <b>Новая заявка на курс</b>\nКурс: {html.escape(course['title'])}\nУченик: {person}\nID: <code>{user_id}</code>",
                reply_markup=approval_keyboard(user_id, payload.course_id),
            )
        except Exception:
            logger.exception("Could not notify admin about enrollment")
    return {"status": status, "message": "Запись оформлена" if status == "active" else "Заявка отправлена администратору"}


@app.get("/api/lesson/{lesson_id}")
async def api_lesson(lesson_id: int, user: dict[str, Any] = Depends(telegram_user)):
    user_id = int(user["id"])
    with db_connection() as conn:
        lesson = conn.execute(
            """
            SELECT l.id, l.course_id, l.title, l.content, l.position,
                   CASE WHEN p.lesson_id IS NULL THEN 0 ELSE 1 END AS is_completed
            FROM lessons l
            JOIN enrollments e ON e.course_id=l.course_id AND e.user_id=? AND e.status='active'
            LEFT JOIN lesson_progress p ON p.lesson_id=l.id AND p.user_id=?
            WHERE l.id=?
            """,
            (user_id, user_id, lesson_id),
        ).fetchone()
    if not lesson:
        raise HTTPException(status_code=404, detail="Урок недоступен. Проверьте запись на курс.")
    return dict(lesson)


@app.post("/api/lesson/{lesson_id}/complete")
async def api_complete_lesson(lesson_id: int, user: dict[str, Any] = Depends(telegram_user)):
    user_id = int(user["id"])
    with db_connection() as conn:
        lesson = conn.execute(
            """
            SELECT l.id FROM lessons l JOIN enrollments e
                ON e.course_id=l.course_id AND e.user_id=? AND e.status='active'
            WHERE l.id=?
            """,
            (user_id, lesson_id),
        ).fetchone()
        if not lesson:
            raise HTTPException(status_code=404, detail="Урок недоступен")
        conn.execute("INSERT OR IGNORE INTO lesson_progress(user_id, lesson_id) VALUES(?,?)", (user_id, lesson_id))
        stats = conn.execute(
            """
            SELECT COUNT(*) AS total,
                   (SELECT COUNT(*) FROM lesson_progress p JOIN lessons l2 ON l2.id=p.lesson_id
                    WHERE p.user_id=? AND l2.course_id=(SELECT course_id FROM lessons WHERE id=?)) AS done
            FROM lessons WHERE course_id=(SELECT course_id FROM lessons WHERE id=?)
            """,
            (user_id, lesson_id, lesson_id),
        ).fetchone()
    return {"ok": True, "completed": int(stats["done"]), "total": int(stats["total"])}


@app.post("/api/support")
async def api_support(payload: SupportRequest, user: dict[str, Any] = Depends(telegram_user)):
    user_id = int(user["id"])
    save_user_from_dict(user)
    with db_connection() as conn:
        conn.execute("INSERT INTO support_messages(user_id, message) VALUES(?,?)", (user_id, payload.message.strip()))
    if bot and ADMIN_ID:
        try:
            await bot.send_message(
                ADMIN_ID,
                f"Сообщение из Mini App\nОт: {user_id}\n\n{payload.message.strip()}\n\nОтвет: /reply {user_id} текст",
                parse_mode=None,
            )
        except Exception:
            logger.exception("Could not forward Mini App support message")
    return {"ok": True}


# ---------------------------------------------------------------------------
# Telegram bot keyboards and display helpers
# ---------------------------------------------------------------------------

class AdminFlow(StatesGroup):
    course_title = State()
    course_description = State()
    course_price = State()
    lesson_course_id = State()
    lesson_title = State()
    lesson_content = State()
    broadcast_text = State()


class UserFlow(StatesGroup):
    support_message = State()


def main_keyboard(user_id: int) -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton(text="📚 Каталог курсов"), KeyboardButton(text="🎓 Мои курсы")],
        [KeyboardButton(text="📱 Открыть Mini App"), KeyboardButton(text="👤 Профиль")],
        [KeyboardButton(text="❓ Помощь")],
    ]
    if is_admin(user_id):
        rows.append([KeyboardButton(text="🛠 Админ-панель")])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True, input_field_placeholder="Выберите раздел")


def app_keyboard() -> InlineKeyboardMarkup | None:
    url = webapp_url()
    if not url:
        return None
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🚀 Открыть учебную платформу", web_app=WebAppInfo(url=url))]])


def approval_keyboard(user_id: int, course_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Одобрить", callback_data=f"admin:approve:{user_id}:{course_id}"),
        InlineKeyboardButton(text="❌ Отклонить", callback_data=f"admin:reject:{user_id}:{course_id}"),
    ]])


def admin_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ Добавить курс", callback_data="admin:add_course")],
        [InlineKeyboardButton(text="➕ Добавить урок", callback_data="admin:add_lesson")],
        [InlineKeyboardButton(text="📥 Заявки на обучение", callback_data="admin:pending")],
        [InlineKeyboardButton(text="📚 Список курсов", callback_data="admin:courses")],
        [InlineKeyboardButton(text="📊 Статистика", callback_data="admin:stats")],
        [InlineKeyboardButton(text="📢 Рассылка ученикам", callback_data="admin:broadcast")],
    ])


def course_text(course: sqlite3.Row) -> str:
    lesson_count = int(course["lesson_count"] or 0) if "lesson_count" in course.keys() else 0
    return (
        f"<b>{html.escape(course['title'])}</b>\n\n"
        f"{html.escape(course['description'])}\n\n"
        f"💳 Стоимость: <b>{money_text(int(course['price']))}</b>\n"
        f"📖 Уроков: {lesson_count}"
    )


def get_courses(active_only: bool = True) -> list[sqlite3.Row]:
    query = """
        SELECT c.*, (SELECT COUNT(*) FROM lessons l WHERE l.course_id=c.id) AS lesson_count
        FROM courses c
    """
    if active_only:
        query += " WHERE c.is_active=1"
    query += " ORDER BY c.id DESC"
    with db_connection() as conn:
        return conn.execute(query).fetchall()


def catalog_keyboard() -> InlineKeyboardMarkup:
    courses = get_courses()
    rows = [[InlineKeyboardButton(text=f"📘 {c['title'][:45]}", callback_data=f"course:{c['id']}")] for c in courses]
    if not rows:
        rows = [[InlineKeyboardButton(text="Пока курсов нет", callback_data="noop")]]
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def send_catalog(message: Message) -> None:
    courses = get_courses()
    if not courses:
        await message.answer("📚 Каталог пока пуст. Новые программы скоро появятся!", reply_markup=main_keyboard(message.from_user.id))
        return
    await message.answer("📚 <b>Каталог курсов</b>\nВыберите курс, чтобы посмотреть программу и условия:", reply_markup=catalog_keyboard())


async def show_course(target: Message | CallbackQuery, course_id: int) -> None:
    with db_connection() as conn:
        course = conn.execute(
            "SELECT c.*, (SELECT COUNT(*) FROM lessons l WHERE l.course_id=c.id) AS lesson_count FROM courses c WHERE c.id=? AND c.is_active=1",
            (course_id,),
        ).fetchone()
    if not course:
        text = "Курс не найден или больше не опубликован."
        if isinstance(target, CallbackQuery):
            await target.message.edit_text(text)
        else:
            await target.answer(text)
        return
    user_id = target.from_user.id
    with db_connection() as conn:
        enrollment = conn.execute("SELECT status FROM enrollments WHERE user_id=? AND course_id=?", (user_id, course_id)).fetchone()
    status = enrollment["status"] if enrollment else None
    buttons: list[list[InlineKeyboardButton]] = []
    if status == "active":
        buttons.append([InlineKeyboardButton(text="🎓 Перейти к урокам", callback_data=f"mycourse:{course_id}")])
    elif status == "pending":
        buttons.append([InlineKeyboardButton(text="⏳ Заявка рассматривается", callback_data="noop")])
    else:
        buttons.append([InlineKeyboardButton(text="✅ Записаться на курс", callback_data=f"enroll:{course_id}")])
    buttons.append([InlineKeyboardButton(text="📱 Открыть Mini App", web_app=WebAppInfo(url=webapp_url()))] if webapp_url() else [InlineKeyboardButton(text="↩️ Каталог", callback_data="catalog")])
    markup = InlineKeyboardMarkup(inline_keyboard=buttons)
    if isinstance(target, CallbackQuery):
        await target.message.edit_text(course_text(course), reply_markup=markup)
    else:
        await target.answer(course_text(course), reply_markup=markup)


async def show_my_courses(message: Message) -> None:
    with db_connection() as conn:
        rows = conn.execute(
            """
            SELECT c.id, c.title, e.status,
                   (SELECT COUNT(*) FROM lessons l WHERE l.course_id=c.id) AS total,
                   (SELECT COUNT(*) FROM lesson_progress p JOIN lessons l ON l.id=p.lesson_id
                    WHERE p.user_id=? AND l.course_id=c.id) AS done
            FROM enrollments e JOIN courses c ON c.id=e.course_id
            WHERE e.user_id=? AND e.status IN ('active','pending') ORDER BY e.updated_at DESC
            """,
            (message.from_user.id, message.from_user.id),
        ).fetchall()
    if not rows:
        await message.answer("🎓 Вы ещё не записаны на курсы. Откройте каталог и выберите программу!", reply_markup=main_keyboard(message.from_user.id))
        return
    buttons = []
    lines = ["🎓 <b>Мои курсы</b>"]
    for row in rows:
        if row["status"] == "pending":
            lines.append(f"\n⏳ {html.escape(row['title'])}: заявка на рассмотрении")
        else:
            lines.append(f"\n📘 {html.escape(row['title'])}: пройдено {row['done']} из {row['total']} уроков")
            buttons.append([InlineKeyboardButton(text=f"Открыть: {row['title'][:35]}", callback_data=f"mycourse:{row['id']}")])
    await message.answer("".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons) if buttons else None)


async def show_lessons(callback: CallbackQuery, course_id: int) -> None:
    with db_connection() as conn:
        enrollment = conn.execute("SELECT status FROM enrollments WHERE user_id=? AND course_id=?", (callback.from_user.id, course_id)).fetchone()
        course = conn.execute("SELECT title FROM courses WHERE id=?", (course_id,)).fetchone()
        lessons = conn.execute(
            """
            SELECT l.id, l.title, l.position,
                   CASE WHEN p.lesson_id IS NULL THEN 0 ELSE 1 END AS is_completed
            FROM lessons l LEFT JOIN lesson_progress p ON p.lesson_id=l.id AND p.user_id=?
            WHERE l.course_id=? ORDER BY l.position, l.id
            """,
            (callback.from_user.id, course_id),
        ).fetchall()
    if not enrollment or enrollment["status"] != "active":
        return
    buttons = []
    for lesson in lessons:
        mark = "✅" if lesson["is_completed"] else "▶️"
        buttons.append([InlineKeyboardButton(text=f"{mark} {lesson['position']}. {lesson['title'][:45]}", callback_data=f"lesson:{lesson['id']}")])
    buttons.append([InlineKeyboardButton(text="📚 К каталогу", callback_data="catalog")])
    text = f"🎓 <b>{html.escape(course['title'] if course else 'Курс')}</b>\nВыберите урок:"
    if not lessons:
        text += "\n\nУроки пока не добавлены."
    await callback.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


# ---------------------------------------------------------------------------
# Bot commands and user flows
# ---------------------------------------------------------------------------

@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    save_user(message.from_user)
    first_name = html.escape(message.from_user.first_name or "друг")
    text = (
        f"👋 <b>Добро пожаловать в онлайн-академию, {first_name}!</b>\n\n"
        "Здесь вы можете учиться в удобном темпе и развивать навыки шаг за шагом.\n\n"
        "📚 Выбирайте подходящие курсы\n"
        "📖 Изучайте материалы и проходите уроки\n"
        "📈 Отслеживайте свой прогресс\n"
        "💬 Задавайте вопросы команде поддержки\n\n"
        "Готовы начать? Нажмите «Каталог курсов» или откройте учебную платформу кнопкой Mini App ниже."
    )
    await message.answer(text, reply_markup=main_keyboard(message.from_user.id))
    markup = app_keyboard()
    if markup:
        await message.answer("Для полного обучения откройте Mini App: там собраны каталог, уроки и личный прогресс.", reply_markup=markup)
    else:
        await message.answer("Mini App станет доступен после публикации сервиса на Render с HTTPS-адресом.")


@router.message(Command("courses"))
@router.message(F.text == "📚 Каталог курсов")
async def cmd_courses(message: Message):
    await send_catalog(message)


@router.message(Command("mycourses"))
@router.message(F.text == "🎓 Мои курсы")
async def cmd_my_courses(message: Message):
    await show_my_courses(message)


@router.message(Command("app"))
@router.message(F.text == "📱 Открыть Mini App")
async def cmd_app(message: Message):
    markup = app_keyboard()
    if markup:
        await message.answer("🚀 Откройте учебную платформу:", reply_markup=markup)
    else:
        await message.answer("Адрес Mini App пока не настроен. После публикации на Render он появится автоматически.")


@router.message(Command("profile"))
@router.message(F.text == "👤 Профиль")
async def cmd_profile(message: Message):
    with db_connection() as conn:
        counts = conn.execute(
            """
            SELECT COUNT(DISTINCT e.course_id) AS courses,
                   COUNT(DISTINCT p.lesson_id) AS completed
            FROM users u LEFT JOIN enrollments e ON e.user_id=u.id AND e.status='active'
            LEFT JOIN lesson_progress p ON p.user_id=u.id WHERE u.id=?
            """,
            (message.from_user.id,),
        ).fetchone()
    await message.answer(
        f"👤 <b>Ваш профиль</b>\nИмя: {html.escape(message.from_user.full_name)}\n"
        f"Telegram ID: <code>{message.from_user.id}</code>\n"
        f"Активных курсов: <b>{counts['courses']}</b>\nПройдено уроков: <b>{counts['completed']}</b>",
        reply_markup=main_keyboard(message.from_user.id),
    )


@router.message(Command("id"))
async def cmd_id(message: Message):
    await message.answer(f"Ваш Telegram ID: <code>{message.from_user.id}</code>")


@router.message(Command("support"))
@router.message(F.text == "❓ Помощь")
async def cmd_support(message: Message, state: FSMContext):
    await state.set_state(UserFlow.support_message)
    await message.answer("❓ Напишите одним сообщением ваш вопрос. Администратор получит его и ответит вам здесь. Для отмены отправьте /cancel.")


@router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("Действие отменено.", reply_markup=main_keyboard(message.from_user.id))


@router.message(UserFlow.support_message)
async def receive_support_message(message: Message, state: FSMContext):
    if not message.text or len(message.text.strip()) < 2:
        await message.answer("Пожалуйста, отправьте вопрос текстом.")
        return
    save_user(message.from_user)
    with db_connection() as conn:
        conn.execute("INSERT INTO support_messages(user_id, message) VALUES(?,?)", (message.from_user.id, message.text.strip()[:1500]))
    if bot and ADMIN_ID:
        try:
            await bot.send_message(
                ADMIN_ID,
                f"Вопрос от ученика\nИмя: {message.from_user.full_name}\n"
                f"ID: {message.from_user.id}\n\n{message.text.strip()[:1500]}\n\n"
                f"Ответить: /reply {message.from_user.id} ваш текст",
                parse_mode=None,
            )
        except Exception:
            logger.exception("Could not forward support message")
    await state.clear()
    await message.answer("✅ Ваш вопрос отправлен. Администратор ответит вам в этом чате.", reply_markup=main_keyboard(message.from_user.id))


@router.message(Command("reply"))
async def cmd_reply(message: Message):
    if not is_admin(message.from_user.id):
        return
    parts = (message.text or "").split(maxsplit=2)
    if len(parts) < 3 or not parts[1].isdigit():
        await message.answer("Формат: <code>/reply TELEGRAM_ID текст ответа</code>")
        return
    target_id = int(parts[1])
    try:
        await bot.send_message(target_id, "Ответ администратора:\n\n" + parts[2], parse_mode=None)
        await message.answer("✅ Ответ отправлен.")
    except Exception as exc:
        await message.answer(f"Не удалось отправить ответ: {html.escape(str(exc)[:250])}")


# ---------------------------------------------------------------------------
# Course enrollment and lesson callbacks
# ---------------------------------------------------------------------------

@router.callback_query(F.data == "noop")
async def noop_callback(callback: CallbackQuery):
    await callback.answer()


@router.callback_query(F.data == "catalog")
async def callback_catalog(callback: CallbackQuery):
    courses = get_courses()
    rows = [[InlineKeyboardButton(text=f"📘 {c['title'][:45]}", callback_data=f"course:{c['id']}")] for c in courses]
    if not rows:
        rows = [[InlineKeyboardButton(text="Пока курсов нет", callback_data="noop")]]
    await callback.message.edit_text("📚 <b>Каталог курсов</b>\nВыберите программу:", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await callback.answer()


@router.callback_query(F.data.startswith("course:"))
async def callback_course(callback: CallbackQuery):
    await show_course(callback, int(callback.data.split(":", 1)[1]))
    await callback.answer()


@router.callback_query(F.data.startswith("enroll:"))
async def callback_enroll(callback: CallbackQuery):
    course_id = int(callback.data.split(":", 1)[1])
    save_user(callback.from_user)
    with db_connection() as conn:
        course = conn.execute("SELECT id, title, price FROM courses WHERE id=? AND is_active=1", (course_id,)).fetchone()
        if not course:
            await callback.answer("Курс не найден", show_alert=True)
            return
        old = conn.execute("SELECT status FROM enrollments WHERE user_id=? AND course_id=?", (callback.from_user.id, course_id)).fetchone()
        if old and old["status"] == "active":
            await callback.answer("Вы уже записаны на этот курс", show_alert=True)
            await show_lessons(callback, course_id)
            return
        if old and old["status"] == "pending":
            await callback.answer("Ваша заявка уже рассматривается", show_alert=True)
            return
        status = "active" if int(course["price"]) == 0 else "pending"
        conn.execute(
            """INSERT INTO enrollments(user_id,course_id,status) VALUES(?,?,?)
               ON CONFLICT(user_id,course_id) DO UPDATE SET status=excluded.status, updated_at=CURRENT_TIMESTAMP""",
            (callback.from_user.id, course_id, status),
        )
    if status == "active":
        await callback.answer("Вы записаны на курс!", show_alert=True)
        await show_lessons(callback, course_id)
    else:
        if bot and ADMIN_ID:
            try:
                await bot.send_message(
                    ADMIN_ID,
                    f"📝 <b>Новая заявка</b>\nКурс: {html.escape(course['title'])}\nУченик: {html.escape(callback.from_user.full_name)}\nID: <code>{callback.from_user.id}</code>",
                    reply_markup=approval_keyboard(callback.from_user.id, course_id),
                )
            except Exception:
                logger.exception("Could not notify admin about bot enrollment")
        await callback.message.edit_text("⏳ Заявка отправлена администратору. После проверки вы получите уведомление.")
        await callback.answer()


@router.callback_query(F.data.startswith("mycourse:"))
async def callback_mycourse(callback: CallbackQuery):
    await show_lessons(callback, int(callback.data.split(":", 1)[1]))
    await callback.answer()


@router.callback_query(F.data.startswith("lesson:"))
async def callback_lesson(callback: CallbackQuery):
    lesson_id = int(callback.data.split(":", 1)[1])
    with db_connection() as conn:
        lesson = conn.execute(
            """SELECT l.*, e.status,
                      CASE WHEN p.lesson_id IS NULL THEN 0 ELSE 1 END AS is_completed
               FROM lessons l JOIN enrollments e ON e.course_id=l.course_id AND e.user_id=?
               LEFT JOIN lesson_progress p ON p.lesson_id=l.id AND p.user_id=?
               WHERE l.id=?""",
            (callback.from_user.id, callback.from_user.id, lesson_id),
        ).fetchone()
    if not lesson or lesson["status"] != "active":
        await callback.answer("Урок недоступен", show_alert=True)
        return
    content = f"УРОК: {lesson['title']}\n\n{lesson['content']}"
    buttons = []
    if not lesson["is_completed"]:
        buttons.append([InlineKeyboardButton(text="✅ Отметить как пройденный", callback_data=f"complete:{lesson_id}")])
    buttons.append([InlineKeyboardButton(text="↩️ К списку уроков", callback_data=f"mycourse:{lesson['course_id']}")])
    await callback.message.edit_text(content[:3900], reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons), parse_mode=None)
    await callback.answer()


@router.callback_query(F.data.startswith("complete:"))
async def callback_complete(callback: CallbackQuery):
    lesson_id = int(callback.data.split(":", 1)[1])
    with db_connection() as conn:
        lesson = conn.execute(
            "SELECT l.course_id FROM lessons l JOIN enrollments e ON e.course_id=l.course_id AND e.user_id=? AND e.status='active' WHERE l.id=?",
            (callback.from_user.id, lesson_id),
        ).fetchone()
        if not lesson:
            await callback.answer("Урок недоступен", show_alert=True)
            return
        conn.execute("INSERT OR IGNORE INTO lesson_progress(user_id,lesson_id) VALUES(?,?)", (callback.from_user.id, lesson_id))
        course_id = int(lesson["course_id"])
    await callback.answer("Прогресс сохранён! 🎉")
    await show_lessons(callback, course_id)


# ---------------------------------------------------------------------------
# Admin panel and admin workflows
# ---------------------------------------------------------------------------

@router.message(Command("admin"))
@router.message(F.text == "🛠 Админ-панель")
async def cmd_admin(message: Message):
    if not is_admin(message.from_user.id):
        await message.answer("У вас нет доступа к этому разделу.")
        return
    await message.answer("🛠 <b>Панель администратора</b>\nВыберите действие:", reply_markup=admin_keyboard())


@router.callback_query(F.data.in_({"admin:add_course", "admin:add_lesson", "admin:pending", "admin:courses", "admin:stats", "admin:broadcast"}))
async def callback_admin(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    action = callback.data
    if action == "admin:add_course":
        await state.set_state(AdminFlow.course_title)
        await callback.message.answer("Введите название нового курса (до 100 символов). Для отмены: /cancel")
    elif action == "admin:add_lesson":
        courses = get_courses(active_only=False)
        if not courses:
            await callback.message.answer("Сначала создайте хотя бы один курс.")
        else:
            listing = "\n".join(f"ID <code>{c['id']}</code> · {html.escape(c['title'])}" for c in courses)
            await state.set_state(AdminFlow.lesson_course_id)
            await callback.message.answer("К какому курсу добавить урок? Отправьте ID курса:\n\n" + listing)
    elif action == "admin:pending":
        with db_connection() as conn:
            rows = conn.execute(
                "SELECT e.user_id,e.course_id,u.first_name,u.username,c.title FROM enrollments e JOIN users u ON u.id=e.user_id JOIN courses c ON c.id=e.course_id WHERE e.status='pending' ORDER BY e.created_at",
            ).fetchall()
        if not rows:
            await callback.message.answer("Новых заявок нет.")
        else:
            for row in rows:
                name = html.escape(row["first_name"] or row["username"] or str(row["user_id"]))
                await callback.message.answer(
                    f"📝 <b>{html.escape(row['title'])}</b>\nУченик: {name}\nID: <code>{row['user_id']}</code>",
                    reply_markup=approval_keyboard(int(row["user_id"]), int(row["course_id"])),
                )
    elif action == "admin:courses":
        courses = get_courses(active_only=False)
        if not courses:
            await callback.message.answer("Курсы ещё не созданы.")
        else:
            text = "КУРСЫ\n\n" + "\n".join(
                f"ID {c['id']} · {c['title']} · {money_text(int(c['price']))} · уроков: {c['lesson_count']} · {'опубликован' if c['is_active'] else 'скрыт'}"
                for c in courses
            )
            await callback.message.answer(text[:3900], parse_mode=None)
    elif action == "admin:stats":
        with db_connection() as conn:
            users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            courses = conn.execute("SELECT COUNT(*) FROM courses WHERE is_active=1").fetchone()[0]
            lessons = conn.execute("SELECT COUNT(*) FROM lessons").fetchone()[0]
            active = conn.execute("SELECT COUNT(*) FROM enrollments WHERE status='active'").fetchone()[0]
            pending = conn.execute("SELECT COUNT(*) FROM enrollments WHERE status='pending'").fetchone()[0]
            completed = conn.execute("SELECT COUNT(*) FROM lesson_progress").fetchone()[0]
        await callback.message.answer(
            "📊 <b>Статистика платформы</b>\n"
            f"Пользователей: <b>{users}</b>\nКурсов: <b>{courses}</b>\nУроков: <b>{lessons}</b>\n"
            f"Активных записей: <b>{active}</b>\nЗаявок на рассмотрении: <b>{pending}</b>\nПройдено уроков всего: <b>{completed}</b>"
        )
    elif action == "admin:broadcast":
        await state.set_state(AdminFlow.broadcast_text)
        await callback.message.answer("Отправьте текст рассылки ученикам. Для отмены: /cancel")
    await callback.answer()


@router.message(AdminFlow.course_title)
async def admin_course_title(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        await state.clear()
        return
    value = (message.text or "").strip()
    if not value or len(value) > 100:
        await message.answer("Название должно содержать от 1 до 100 символов. Попробуйте ещё раз.")
        return
    await state.update_data(course_title=value)
    await state.set_state(AdminFlow.course_description)
    await message.answer("Теперь отправьте описание курса (до 600 символов).")


@router.message(AdminFlow.course_description)
async def admin_course_description(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        await state.clear()
        return
    value = (message.text or "").strip()
    if not value or len(value) > 600:
        await message.answer("Описание должно содержать от 1 до 600 символов. Попробуйте ещё раз.")
        return
    await state.update_data(course_description=value)
    await state.set_state(AdminFlow.course_price)
    await message.answer(f"Укажите стоимость целым числом в {CURRENCY}. Для бесплатного курса отправьте 0.")


@router.message(AdminFlow.course_price)
async def admin_course_price(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        await state.clear()
        return
    raw = (message.text or "").strip().replace(" ", "")
    if not raw.isdigit() or int(raw) > 2_000_000_000:
        await message.answer("Введите целое неотрицательное число, например 0 или 250000.")
        return
    data = await state.get_data()
    with db_connection() as conn:
        cursor = conn.execute(
            "INSERT INTO courses(title,description,price) VALUES(?,?,?)",
            (data["course_title"], data["course_description"], int(raw)),
        )
        course_id = cursor.lastrowid
    await state.clear()
    await message.answer(f"✅ Курс создан! ID: <code>{course_id}</code>\nТеперь добавьте уроки через /admin → «Добавить урок».", reply_markup=main_keyboard(message.from_user.id))


@router.message(AdminFlow.lesson_course_id)
async def admin_lesson_course_id(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        await state.clear()
        return
    raw = (message.text or "").strip()
    if not raw.isdigit():
        await message.answer("Отправьте числовой ID курса.")
        return
    with db_connection() as conn:
        course = conn.execute("SELECT id,title FROM courses WHERE id=?", (int(raw),)).fetchone()
    if not course:
        await message.answer("Курс с таким ID не найден. Проверьте ID и отправьте снова.")
        return
    await state.update_data(lesson_course_id=int(raw))
    await state.set_state(AdminFlow.lesson_title)
    await message.answer(f"Курс: <b>{html.escape(course['title'])}</b>\nВведите название урока (до 120 символов).")


@router.message(AdminFlow.lesson_title)
async def admin_lesson_title(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        await state.clear()
        return
    value = (message.text or "").strip()
    if not value or len(value) > 120:
        await message.answer("Название урока должно содержать от 1 до 120 символов.")
        return
    await state.update_data(lesson_title=value)
    await state.set_state(AdminFlow.lesson_content)
    await message.answer("Отправьте материал урока текстом (до 10 000 символов).")


@router.message(AdminFlow.lesson_content)
async def admin_lesson_content(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        await state.clear()
        return
    value = (message.text or "").strip()
    if not value or len(value) > 10000:
        await message.answer("Материал должен содержать от 1 до 10 000 символов.")
        return
    data = await state.get_data()
    with db_connection() as conn:
        position = conn.execute("SELECT COALESCE(MAX(position),0)+1 FROM lessons WHERE course_id=?", (data["lesson_course_id"],)).fetchone()[0]
        cursor = conn.execute(
            "INSERT INTO lessons(course_id,title,content,position) VALUES(?,?,?,?)",
            (data["lesson_course_id"], data["lesson_title"], value, position),
        )
        lesson_id = cursor.lastrowid
    await state.clear()
    await message.answer(f"✅ Урок добавлен! ID: <code>{lesson_id}</code>, номер в курсе: {position}.", reply_markup=main_keyboard(message.from_user.id))


@router.message(AdminFlow.broadcast_text)
async def admin_broadcast(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        await state.clear()
        return
    text = (message.text or "").strip()
    if not text or len(text) > 3500:
        await message.answer("Отправьте текст рассылки до 3500 символов.")
        return
    await state.clear()
    with db_connection() as conn:
        users = [int(row[0]) for row in conn.execute("SELECT id FROM users").fetchall()]
    sent = 0
    failed = 0
    for user_id in users:
        try:
            await bot.send_message(user_id, "Новости учебной платформы\n\n" + text, parse_mode=None)
            sent += 1
            await asyncio.sleep(0.04)
        except Exception:
            failed += 1
    await message.answer(f"📨 Рассылка завершена. Доставлено: {sent}. Не доставлено: {failed}.")


@router.callback_query(F.data.startswith("admin:approve:"))
async def admin_approve(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    _, _, user_text, course_text = callback.data.split(":")
    user_id, course_id = int(user_text), int(course_text)
    with db_connection() as conn:
        row = conn.execute(
            "SELECT c.title FROM enrollments e JOIN courses c ON c.id=e.course_id WHERE e.user_id=? AND e.course_id=? AND e.status='pending'",
            (user_id, course_id),
        ).fetchone()
        if not row:
            await callback.answer("Заявка уже обработана", show_alert=True)
            return
        conn.execute("UPDATE enrollments SET status='active',updated_at=CURRENT_TIMESTAMP WHERE user_id=? AND course_id=?", (user_id, course_id))
    try:
        await bot.send_message(user_id, f"🎉 Ваша заявка на курс <b>{html.escape(row['title'])}</b> одобрена! Откройте раздел «Мои курсы» и начинайте обучение.")
    except Exception:
        logger.info("Could not notify user %s about approval", user_id)
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.answer("Заявка одобрена")


@router.callback_query(F.data.startswith("admin:reject:"))
async def admin_reject(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    _, _, user_text, course_text = callback.data.split(":")
    user_id, course_id = int(user_text), int(course_text)
    with db_connection() as conn:
        row = conn.execute(
            "SELECT c.title FROM enrollments e JOIN courses c ON c.id=e.course_id WHERE e.user_id=? AND e.course_id=? AND e.status='pending'",
            (user_id, course_id),
        ).fetchone()
        if not row:
            await callback.answer("Заявка уже обработана", show_alert=True)
            return
        conn.execute("UPDATE enrollments SET status='rejected',updated_at=CURRENT_TIMESTAMP WHERE user_id=? AND course_id=?", (user_id, course_id))
    try:
        await bot.send_message(user_id, f"Ваша заявка на курс <b>{html.escape(row['title'])}</b> пока не одобрена. Напишите администратору через раздел «Помощь», чтобы уточнить детали.")
    except Exception:
        logger.info("Could not notify user %s about rejection", user_id)
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.answer("Заявка отклонена")


# ---------------------------------------------------------------------------
# Fallback
# ---------------------------------------------------------------------------

@router.message()
async def fallback(message: Message):
    if message.text and message.text.startswith("/"):
        await message.answer("Неизвестная команда. Нажмите /start, чтобы открыть меню.")
    else:
        await message.answer("Выберите нужный раздел в меню ниже или отправьте /start.", reply_markup=main_keyboard(message.from_user.id))


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("bot:app", host="0.0.0.0", port=int(os.getenv("PORT", "8000")), reload=False)
