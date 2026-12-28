import os
import json
import tempfile
from pathlib import Path
from curl_cffi.requests import AsyncSession
from dotenv import load_dotenv
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

load_dotenv()

BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
BOT_SECRET_KEY = os.environ["BOT_SECRET_KEY"]
ZLIB_DOMAIN = os.environ["ZLIB_DOMAIN"].rstrip("/")
COOKIES = {
    "remix_userid": os.environ["ZLIB_REMIX_USERID"],
    "remix_userkey": os.environ["ZLIB_REMIX_USERKEY"],
}

SESSIONS_FILE = Path("sessions.json")


def load_sessions() -> set[int]:
    if SESSIONS_FILE.exists():
        try:
            return set(json.loads(SESSIONS_FILE.read_text()))
        except Exception:
            return set()
    return set()


def save_sessions(sessions: set[int]):
    SESSIONS_FILE.write_text(json.dumps(list(sessions)))


AUTHENTICATED_USERS = load_sessions()


def is_authorized(user_id: int) -> bool:
    return user_id in AUTHENTICATED_USERS


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if is_authorized(update.effective_user.id):
        await update.message.reply_text("Ya tenés sesión iniciada. Escribime el título o autor del libro que buscás.")
    else:
        await update.message.reply_text(
            "Para usar este bot, enviá:\n`/login clave_secreta`",
            parse_mode="Markdown",
        )


async def login(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id

    try:
        await update.message.delete()
    except Exception:
        pass

    if len(context.args) != 1:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text="Formato incorrecto. Usá: `/login clave_secreta`",
            parse_mode="Markdown",
        )
        return

    if context.args[0] == BOT_SECRET_KEY:
        AUTHENTICATED_USERS.add(user_id)
        save_sessions(AUTHENTICATED_USERS)
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text="✅ ¡Listo! Ya podés buscar y descargar libros.",
        )
    else:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text="❌ Clave incorrecta.",
        )


async def logout(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    AUTHENTICATED_USERS.discard(user_id)
    save_sessions(AUTHENTICATED_USERS)
    await update.message.reply_text("Sesión cerrada.")


async def search_book(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if not is_authorized(user_id):
        await update.message.reply_text(
            "No estás autorizado. Enviá `/login clave_secreta` primero.",
            parse_mode="Markdown",
        )
        return

    query = update.message.text.strip()
    msg = await update.message.reply_text(f"Buscando «{query}»...")

    try:
        async with AsyncSession(impersonate="chrome124", cookies=COOKIES, timeout=30, http_version=1,) as session:
            resp = await session.post(
                f"{ZLIB_DOMAIN}/eapi/book/search",
                data={"message": query, "limit": 5},
            )
            resp.raise_for_status()
            data = resp.json()

        books = data.get("books", [])
        if not books:
            await msg.edit_text("No encontré resultados para esa búsqueda.")
            return

        lines = ["📚 *Elegí el libro para descargar:*\n"]
        buttons = []

        for idx, b in enumerate(books[:5], start=1):
            book_id = b.get("id")
            book_hash = b.get("hash")
            title = b.get("title", "Sin título")
            author = b.get("author") or "Autor desconocido"
            language = b.get("language") or "Idioma N/A"
            ext = (b.get("extension") or "").upper()
            size = b.get("filesizeString") or ""

            lines.append(
                f"*{idx}. {title}*\n"
                f"   👤 {author}\n"
                f"   🌐 {language} · 📄 {ext} · 💾 {size}\n"
            )
            buttons.append(
                InlineKeyboardButton(str(idx), callback_data=f"dl:{book_id}:{book_hash}")
            )

        await msg.edit_text(
            "\n".join(lines),
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([buttons]),
        )
    except Exception as e:
        await msg.edit_text(f"Error al buscar en Z-Library: {e}")


async def download_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    if not is_authorized(query.from_user.id):
        await query.edit_message_text("No estás autorizado.")
        return

    _, book_id, book_hash = query.data.split(":")
    await query.edit_message_text("Descargando archivo...")

    tmp_path = None
    try:
        async with AsyncSession(impersonate="chrome", cookies=COOKIES, timeout=60) as session:
            dl_info = await session.get(f"{ZLIB_DOMAIN}/eapi/book/{book_id}/{book_hash}/file")
            dl_info.raise_for_status()
            file_data = dl_info.json().get("file", {})
            dl_url = file_data.get("downloadLink")
            filename = f"{book_id}.{file_data.get('extension', 'epub')}"

            if not dl_url:
                await query.edit_message_text("No se pudo obtener el link (¿límite diario alcanzado?).")
                return

            file_resp = await session.get(dl_url)
            file_resp.raise_for_status()

            if len(file_resp.content) > 50 * 1024 * 1024:
                await query.edit_message_text("El archivo supera el límite de 50 MB de Telegram.")
                return

            with tempfile.NamedTemporaryFile(delete=False, suffix=f"_{filename}") as tmp:
                tmp.write(file_resp.content)
                tmp_path = tmp.name

        with open(tmp_path, "rb") as doc:
            await context.bot.send_document(
                chat_id=query.message.chat_id,
                document=doc,
                filename=filename,
            )
        await query.delete_message()
    except Exception as e:
        await query.edit_message_text(f"Error al descargar: {e}")
    finally:
        if tmp_path and os.path.exists(tmp_path):
            os.remove(tmp_path)

class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, format, *args):
        pass  # Evita llenar los logs de Render con cada ping


def start_health_server():
    port = int(os.environ.get("PORT", 10000))
    server = HTTPServer(("0.0.0.0", port), HealthHandler)
    server.serve_forever()

def main():
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("login", login))
    app.add_handler(CommandHandler("logout", logout))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, search_book))
    app.add_handler(CallbackQueryHandler(download_callback, pattern=r"^dl:"))
    threading.Thread(target=start_health_server, daemon=True).start()
    app.run_polling()


if __name__ == "__main__":
    main()