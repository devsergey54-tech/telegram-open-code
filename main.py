import html
import json
import os
import secrets
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import httpx
from fastapi import FastAPI, Form, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatType
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

ADMIN_ID = int(os.getenv("ADMIN_ID", "6409343311"))
DB_PATH = Path(os.getenv("SETTINGS_DB", "data/settings.db"))
PANEL_TOKEN = os.getenv("ADMIN_PANEL_TOKEN", "")
DEFAULT_BASE_URL = os.getenv("LLM_BASE_URL", "https://api.openai.com/v1")
DEFAULT_MODEL = os.getenv("LLM_MODEL", "gpt-4o-mini")
DEFAULT_PROMPT = os.getenv(
    "SYSTEM_PROMPT",
    "Ты полезный русскоязычный ассистент. Отвечай кратко, точно и по делу.",
)


def db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
    )
    return conn


def get_setting(key: str, default: str = "") -> str:
    with closing(db()) as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row[0] if row else default


def set_setting(key: str, value: str) -> None:
    with closing(db()) as conn:
        conn.execute(
            "INSERT INTO settings(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        conn.commit()


def allowed_chat_ids() -> set[int]:
    raw = get_setting("allowed_chat_ids", "")
    result = set()
    for item in raw.split(","):
        try:
            if item.strip():
                result.add(int(item.strip()))
        except ValueError:
            continue
    return result


def save_allowed_chat_ids(ids: set[int]) -> None:
    set_setting("allowed_chat_ids", ",".join(str(item) for item in sorted(ids)))


def is_admin(update: Update) -> bool:
    return bool(update.effective_user and update.effective_user.id == ADMIN_ID)


async def call_model(text: str) -> str:
    api_key = get_setting("llm_api_key", os.getenv("LLM_API_KEY", ""))
    base_url = get_setting("llm_base_url", DEFAULT_BASE_URL).rstrip("/")
    model = get_setting("llm_model", DEFAULT_MODEL)
    prompt = get_setting("system_prompt", DEFAULT_PROMPT)
    temperature = float(get_setting("temperature", "0.7"))
    max_tokens = int(get_setting("max_tokens", "1200"))
    if not api_key:
        return "Ключ модели ещё не задан. Откройте админку и сохраните API-ключ."
    await refresh_free_models()

    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": prompt},
            {"role": "user", "content": text},
        ],
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    async with httpx.AsyncClient(timeout=90) as client:
        response = await client.post(f"{base_url}/chat/completions", headers=headers, json=payload)
        response.raise_for_status()
        data = response.json()
    return data["choices"][0]["message"]["content"].strip()


def admin_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("Проверить API", callback_data="admin:test"), InlineKeyboardButton("Free-модели", callback_data="admin:free")],
        [InlineKeyboardButton("Выбрать модель", callback_data="admin:model"), InlineKeyboardButton("Настройки", callback_data="admin:settings")],
        [InlineKeyboardButton("Изменить промпт", callback_data="admin:prompt"), InlineKeyboardButton("Добавить эту группу", callback_data="admin:allow")],
        [InlineKeyboardButton("Установить API-ключ", callback_data="admin:key"), InlineKeyboardButton("Показать группы", callback_data="admin:chats")],
    ])


async def test_connection(update: Update, context: ContextTypes.DEFAULT_TYPE) -> str:
    api_key = get_setting("llm_api_key", os.getenv("LLM_API_KEY", ""))
    base = get_setting("llm_base_url", DEFAULT_BASE_URL).rstrip("/")
    if not api_key:
        return "API-ключ не задан. Нажмите «Установить API-ключ»."
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.get(f"{base}/models", headers={"Authorization": f"Bearer {api_key}"})
            response.raise_for_status()
            models = response.json().get("data", [])
        free = await refresh_free_models(force=True)
        return f"Подключение работает. Доступно моделей: {len(models)}; бесплатных: {len(free)}.\nEndpoint: {base}"
    except Exception as exc:
        return f"Ошибка подключения: {exc.__class__.__name__}: {exc}"


async def admin_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not is_admin(update):
        return
    await query.answer()
    action = query.data.split(":", 1)[1]
    if action == "test":
        await query.edit_message_text(await test_connection(update, context), reply_markup=admin_keyboard())
    elif action == "free":
        models = await refresh_free_models(force=True)
        text = "Free-модели не найдены." if not models else "Free-модели:\n" + "\n".join(models[:50])
        await query.edit_message_text(text, reply_markup=admin_keyboard())
    elif action == "settings":
        await query.edit_message_text(
            f"Модель: {get_setting("llm_model", DEFAULT_MODEL)}\n"
            f"Интервал: {get_setting("reply_interval", "0")} сек.\n"
            f"Температура: {get_setting("temperature", "0.7")}\n"
            f"Лимит токенов: {get_setting("max_tokens", "1200")}\n"
            f"Групп: {len(allowed_chat_ids())}", reply_markup=admin_keyboard())
    elif action == "chats":
        ids = allowed_chat_ids()
        await query.edit_message_text("Разрешённые группы:\n" + ("\n".join(map(str, sorted(ids))) if ids else "список пуст"), reply_markup=admin_keyboard())
    elif action == "allow":
        if update.effective_chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
            ids = allowed_chat_ids(); ids.add(update.effective_chat.id); save_allowed_chat_ids(ids)
            message = f"Группа добавлена: {update.effective_chat.id}"
        else:
            message = "Нажмите эту кнопку внутри нужной группы."
        await query.edit_message_text(message, reply_markup=admin_keyboard())
    elif action in ("prompt", "key", "model"):
        context.user_data["pending_admin_action"] = action
        labels = {"prompt": "Отправьте новым сообщением системный промпт:", "key": "Отправьте API-ключ следующим сообщением:", "model": "Отправьте ID модели следующим сообщением:"}
        await query.edit_message_text(labels[action], reply_markup=admin_keyboard())



async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update):
        return
    await update.message.reply_text(
        "Бот активен. Управление доступно только главному администратору.",
        reply_markup=admin_keyboard(),
    )


async def settings_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update):
        return
    prompt = get_setting("system_prompt", DEFAULT_PROMPT)
    model = get_setting("llm_model", DEFAULT_MODEL)
    interval = get_setting("reply_interval", "0")
    await update.message.reply_text(
        f"Модель: {model}\nИнтервал: {interval} сек.\nСистемный промпт: {prompt}"
    )


async def set_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update):
        return
    value = " ".join(context.args).strip()
    if not value:
        await update.message.reply_text("Использование: /set_prompt новый системный промпт")
        return
    set_setting("system_prompt", value)
    await update.message.reply_text("Системный промпт сохранён.")


async def set_model(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update):
        return
    value = " ".join(context.args).strip()
    if not value:
        await update.message.reply_text("Использование: /set_model название-модели")
        return
    set_setting("llm_model", value)
    await update.message.reply_text(f"Модель сохранена: {value}")


async def set_interval(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update):
        return
    try:
        value = max(0, float(context.args[0]))
    except (IndexError, ValueError):
        await update.message.reply_text("Использование: /set_interval 2")
        return
    set_setting("reply_interval", str(value))
    await update.message.reply_text(f"Интервал сохранён: {value} сек.")


async def set_api_key(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update):
        return
    value = " ".join(context.args).strip()
    if not value:
        await update.message.reply_text("Использование: /set_api_key ключ")
        return
    set_setting("llm_api_key", value)
    await update.message.reply_text("API-ключ сохранён.")


async def set_base_url(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update):
        return
    value = " ".join(context.args).strip().rstrip("/")
    if not value.startswith("http"):
        await update.message.reply_text("Использование: /set_base_url https://.../v1")
        return
    set_setting("llm_base_url", value)
    await update.message.reply_text(f"API URL сохранён: {value}")


async def set_temperature(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update):
        return
    try:
        value = min(2.0, max(0.0, float(context.args[0])))
    except (IndexError, ValueError):
        await update.message.reply_text("Использование: /set_temperature 0.7")
        return
    set_setting("temperature", str(value))
    await update.message.reply_text(f"Температура сохранена: {value}")


async def set_max_tokens(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update):
        return
    try:
        value = min(16000, max(100, int(context.args[0])))
    except (IndexError, ValueError):
        await update.message.reply_text("Использование: /set_max_tokens 1200")
        return
    set_setting("max_tokens", str(value))
    await update.message.reply_text(f"Лимит токенов сохранён: {value}")


async def refresh_free_models(force: bool = False) -> list[str]:
    cached_at = float(get_setting("free_models_updated", "0"))
    cached = get_setting("free_models", "")
    if not force and cached and time.time() - cached_at < 86400:
        return json.loads(cached)
    base = get_setting("llm_base_url", DEFAULT_BASE_URL).rstrip("/")
    models = []
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            headers = {"Authorization": f"Bearer {get_setting("llm_api_key", os.getenv("LLM_API_KEY", ""))}"}
            response = await client.get(f"{base}/models", headers=headers)
            response.raise_for_status()
            for item in response.json().get("data", []):
                pricing = item.get("pricing") or {}
                if str(pricing.get("prompt", "")) in {"0", "0.0", "0.000000"} and str(pricing.get("completion", "")) in {"0", "0.0", "0.000000"}:
                    models.append(item.get("id", ""))
    except Exception:
        return json.loads(cached) if cached else []
    models = sorted({item for item in models if item})
    set_setting("free_models", json.dumps(models))
    set_setting("free_models_updated", str(time.time()))
    return models


async def free_models_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update):
        return
    models = await refresh_free_models(force=True)
    if not models:
        await update.message.reply_text("Не удалось получить каталог free-моделей. Проверьте API URL.")
        return
    await update.message.reply_text("Free-модели (обновлено сейчас):\n" + "\n".join(models[:50]))


async def allow_chat(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update):
        return
    chat_id = update.effective_chat.id
    if update.effective_chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        await update.message.reply_text("Эту команду нужно выполнить внутри группы.")
        return
    ids = allowed_chat_ids()
    ids.add(chat_id)
    save_allowed_chat_ids(ids)
    await update.message.reply_text(f"Группа разрешена: {chat_id}")


async def deny_chat(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update):
        return
    chat_id = update.effective_chat.id
    ids = allowed_chat_ids()
    ids.discard(chat_id)
    save_allowed_chat_ids(ids)
    await update.message.reply_text(f"Группа отключена: {chat_id}")


async def chats_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update):
        return
    ids = allowed_chat_ids()
    await update.message.reply_text(
        "Разрешённые группы:\n" + ("\n".join(map(str, sorted(ids))) if ids else "список пуст")
    )


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    # Privacy rule: ignore every non-admin message in private chats and groups.
    if not is_admin(update) or not update.message or not update.message.text:
        return
    pending = context.user_data.pop("pending_admin_action", None)
    if pending:
        value = update.message.text.strip()
        if pending == "prompt":
            set_setting("system_prompt", value); await update.message.reply_text("Промпт сохранён.", reply_markup=admin_keyboard())
        elif pending == "key":
            set_setting("llm_api_key", value); await update.message.reply_text("API-ключ сохранён. Нажмите «Проверить API».", reply_markup=admin_keyboard())
        elif pending == "model":
            set_setting("llm_model", value); await update.message.reply_text(f"Модель сохранена: {value}", reply_markup=admin_keyboard())
        return
    if update.effective_chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
        if update.effective_chat.id not in allowed_chat_ids():
            return
    elif update.effective_chat.type != ChatType.PRIVATE:
        return
    interval = float(get_setting("reply_interval", "0"))
    if interval:
        import asyncio
        await asyncio.sleep(interval)
    try:
        answer = await call_model(update.message.text)
    except Exception as exc:
        answer = f"Ошибка обращения к модели: {exc.__class__.__name__}"
    await update.message.reply_text(answer)


app = FastAPI(title="Telegram Open Code Admin")


def check_panel(token: str) -> None:
    if not PANEL_TOKEN or not secrets.compare_digest(token, PANEL_TOKEN):
        raise HTTPException(status_code=404)


@app.get("/admin/{token}", response_class=HTMLResponse)
async def admin_page(token: str):
    check_panel(token)
    prompt = html.escape(get_setting("system_prompt", DEFAULT_PROMPT))
    model = html.escape(get_setting("llm_model", DEFAULT_MODEL))
    base_url = html.escape(get_setting("llm_base_url", DEFAULT_BASE_URL))
    interval = html.escape(get_setting("reply_interval", "0"))
    free_options = "".join(
        f"<option value='{html.escape(item)}'></option>"
        for item in await refresh_free_models()
    )
    return f"""<!doctype html><meta charset='utf-8'><title>Telegram Open Code</title>
    <style>body{{font:16px system-ui;max-width:760px;margin:40px auto;padding:0 16px}}label{{display:block;margin-top:16px;font-weight:600}}input,textarea{{width:100%;padding:10px;box-sizing:border-box}}textarea{{min-height:140px}}button{{margin-top:20px;padding:11px 18px}}</style>
    <h1>Telegram Open Code</h1><p>Доступ разрешён только по секретной ссылке администратора.</p>
    <form method='post' action='/admin/{token}'>
    <label>Системный промпт<textarea name='prompt'>{prompt}</textarea></label>
    <label>Модель (free-каталог)<input name='model' value='{model}' list='free-models'></label>
    <datalist id='free-models'>{free_options}</datalist>
    <label>OpenAI/OpenCode Base URL<input name='base_url' value='{base_url}'></label>
    <label>API-ключ<input type='password' name='api_key' placeholder='Оставьте пустым, чтобы не менять'></label>
    <label>Интервал ответа, секунд<input name='interval' value='{interval}' type='number' min='0' step='0.1'></label>
    <label>Температура<input name='temperature' value='{html.escape(get_setting("temperature", "0.7"))}' type='number' min='0' max='2' step='0.1'></label>
    <label>Максимум токенов<input name='max_tokens' value='{html.escape(get_setting("max_tokens", "1200"))}' type='number' min='100' max='16000'></label>
    <label>Разрешённые группы (ID через запятую)<input name='allowed_chats' value='{html.escape(get_setting("allowed_chat_ids", ""))}'></label>
    <button type='submit'>Сохранить настройки</button></form>"""


@app.post("/admin/{token}")
async def admin_save(
    token: str,
    prompt: str = Form(""),
    model: str = Form(""),
    base_url: str = Form(""),
    api_key: str = Form(""),
    interval: str = Form("0"),
    allowed_chats: str = Form(""),
    temperature: str = Form("0.7"),
    max_tokens: str = Form("1200"),
):
    check_panel(token)
    if prompt.strip(): set_setting("system_prompt", prompt.strip())
    if model.strip(): set_setting("llm_model", model.strip())
    if base_url.strip(): set_setting("llm_base_url", base_url.strip().rstrip("/"))
    if api_key.strip(): set_setting("llm_api_key", api_key.strip())
    try: set_setting("reply_interval", str(max(0, float(interval))))
    except ValueError: pass
    try: set_setting("temperature", str(min(2, max(0, float(temperature)))))
    except ValueError: pass
    try: set_setting("max_tokens", str(min(16000, max(100, int(max_tokens)))))
    except ValueError: pass
    cleaned = []
    for item in allowed_chats.split(","):
        try:
            if item.strip(): cleaned.append(str(int(item.strip())))
        except ValueError:
            pass
    set_setting("allowed_chat_ids", ",".join(sorted(set(cleaned), key=int)))
    return RedirectResponse(f"/admin/{token}", status_code=303)


def build_application() -> Application:
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is required")
    bot = Application.builder().token(token).build()
    bot.add_handler(CommandHandler("start", start))
    bot.add_handler(CallbackQueryHandler(admin_button, pattern=r"^admin:"))
    bot.add_handler(CommandHandler("settings", settings_command))
    bot.add_handler(CommandHandler("set_prompt", set_prompt))
    bot.add_handler(CommandHandler("set_model", set_model))
    bot.add_handler(CommandHandler("set_interval", set_interval))
    bot.add_handler(CommandHandler("set_api_key", set_api_key))
    bot.add_handler(CommandHandler("set_base_url", set_base_url))
    bot.add_handler(CommandHandler("set_temperature", set_temperature))
    bot.add_handler(CommandHandler("set_max_tokens", set_max_tokens))
    bot.add_handler(CommandHandler("free_models", free_models_command))
    bot.add_handler(CommandHandler("allow_chat", allow_chat))
    bot.add_handler(CommandHandler("deny_chat", deny_chat))
    bot.add_handler(CommandHandler("chats", chats_command))
    bot.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    return bot


if __name__ == "__main__":
    import asyncio
    import uvicorn
    async def run():
        telegram_app = build_application()
        await telegram_app.initialize()
        await telegram_app.start()
        await telegram_app.updater.start_polling()
        config = uvicorn.Config(app, host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
        server = uvicorn.Server(config)
        await server.serve()
    asyncio.run(run())
