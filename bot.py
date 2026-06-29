import os
import re
import logging
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, MessageHandler, CallbackQueryHandler,
    ContextTypes, filters,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("bot")

TINYURL_API = "https://tinyurl.com/api-create.php"
ISGD_API = "https://is.gd/create.php"
URL_RE = re.compile(r"^https?://[^\s]+$", re.IGNORECASE)

# ============================================================
# Health server
# ============================================================
class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.send_header("Content-Type", "text/plain"); self.end_headers()
        self.wfile.write(b"URL Bot alive.")
    def do_HEAD(self):
        self.send_response(200); self.send_header("Content-Type", "text/plain"); self.end_headers()
    def log_message(self, format, *args):
        return

def run_health_server():
    port = int(os.environ.get("PORT", 10000))
    HTTPServer(("0.0.0.0", port), HealthHandler).serve_forever()

# ============================================================
# Shortener logic
# ============================================================
def normalize_url(url: str) -> str:
    url = url.strip()
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    return url

def is_valid_url(url: str) -> bool:
    return bool(URL_RE.match(url))

async def shorten_tinyurl(url: str) -> str:
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.get(TINYURL_API, params={"url": url})
        if resp.status_code != 200:
            raise RuntimeError(f"TinyURL error {resp.status_code}")
        short = resp.text.strip()
        if not short.startswith("http"):
            raise RuntimeError(f"TinyURL: {short}")
        return short

async def shorten_isgd(url: str, alias: str = None) -> str:
    async with httpx.AsyncClient(timeout=15) as client:
        params = {"format": "simple", "url": url}
        if alias:
            params["shorturl"] = alias
        resp = await client.get(ISGD_API, params=params)
        if resp.status_code != 200:
            raise RuntimeError(f"is.gd error {resp.status_code}")
        short = resp.text.strip()
        if "Error" in short or not short.startswith("http"):
            raise RuntimeError(f"is.gd: {short}")
        return short

async def shorten(url: str, alias: str = None):
    """Returns (short_url, service)."""
    if alias:
        return await shorten_isgd(url, alias), "is.gd"
    try:
        return await shorten_tinyurl(url), "tinyurl.com"
    except Exception as e:
        log.warning(f"TinyURL failed, falling back to is.gd: {e}")
        return await shorten_isgd(url), "is.gd"

# ============================================================
# Menus
# ============================================================
def main_menu():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔗 Quick Shorten", callback_data="quick")],
        [InlineKeyboardButton("✏️ Custom Alias", callback_data="custom")],
        [InlineKeyboardButton("ℹ️ How to use", callback_data="help")],
    ])

def back_kb():
    return InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Main Menu", callback_data="home")]])

# ============================================================
# Handlers
# ============================================================
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text(
        "🔗 *URL Shortener*\n\n"
        "Send me any URL and I'll give you a short version.\n\n"
        "Example: paste `https://example.com/very/long/path/here` → get `https://tinyurl.com/abc123`",
        reply_markup=main_menu(),
        parse_mode="Markdown",
    )

async def menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    cb = query.data

    if cb == "home":
        context.user_data.clear()
        await query.edit_message_text(
            "🔗 *URL Shortener*\n\nSend me a URL or pick an option:",
            reply_markup=main_menu(),
            parse_mode="Markdown",
        )
        return

    if cb == "quick":
        context.user_data["mode"] = "quick"
        await query.edit_message_text(
            "🔗 *Quick Shorten*\n\nSend me a URL:",
            reply_markup=back_kb(),
            parse_mode="Markdown",
        )
        return

    if cb == "custom":
        context.user_data["mode"] = "custom_url"
        await query.edit_message_text(
            "✏️ *Custom Alias*\n\nStep 1: Send me the URL you want to shorten.",
            reply_markup=back_kb(),
            parse_mode="Markdown",
        )
        return

    if cb == "help":
        await query.edit_message_text(
            "ℹ️ *How to use*\n\n"
            "• Send any URL → instant short link\n"
            "• Pick *Custom Alias* to set your own name (e.g. `mybrand`)\n\n"
            "Services: TinyURL (default) + is.gd (fallback).\n"
            "Both are free, permanent, and unlimited.",
            reply_markup=back_kb(),
            parse_mode="Markdown",
        )

async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    mode = context.user_data.get("mode")
    text = update.message.text.strip()

    # --- Custom alias step 1: capture URL
    if mode == "custom_url":
        url = normalize_url(text)
        if not is_valid_url(url):
            await update.message.reply_text("⚠️ That doesn't look like a valid URL. Try again.")
            return
        context.user_data["custom_url"] = url
        context.user_data["mode"] = "custom_alias"
        await update.message.reply_text(
            f"✅ URL saved: `{url}`\n\n"
            "Step 2: Send your custom alias (3-30 letters/numbers).\n"
            "Example: `mybrand2026`",
            reply_markup=back_kb(),
            parse_mode="Markdown",
        )
        return

    # --- Custom alias step 2: capture alias and shorten
    if mode == "custom_alias":
        alias = text.strip()
        if not re.match(r"^[a-zA-Z0-9_-]{3,30}$", alias):
            await update.message.reply_text("⚠️ Alias must be 3-30 letters, numbers, _ or -.")
            return
        url = context.user_data.get("custom_url")
        if not url:
            await update.message.reply_text("⚠️ Lost the URL. /start over.")
            context.user_data.clear()
            return
        status = await update.message.reply_text("🔗 Creating custom short link…")
        try:
            short, service = await shorten(url, alias=alias)
            await status.delete()
            await update.message.reply_text(
                f"✅ *Custom short link created!*\n\n"
                f"🔗 Short: `{short}`\n"
                f"📍 Points to: `{url}`\n\n"
                f"_via {service}_",
                reply_markup=main_menu(),
                parse_mode="Markdown",
            )
        except Exception as e:
            try:
                await status.delete()
            except Exception:
                pass
            await update.message.reply_text(
                f"❌ Failed: {e}\n\n_That alias is probably already taken. Try another._",
                reply_markup=main_menu(),
                parse_mode="Markdown",
            )
        finally:
            context.user_data.clear()
        return

    # --- Default: quick shorten whatever URL they sent
    url = normalize_url(text)
    if not is_valid_url(url):
        await update.message.reply_text(
            "⚠️ That doesn't look like a valid URL.\n\nExample: `https://example.com`",
            parse_mode="Markdown",
        )
        return

    status = await update.message.reply_text("🔗 Shortening…")
    try:
        short, service = await shorten(url)
        await status.delete()
        preview = url if len(url) <= 80 else url[:80] + "…"
        await update.message.reply_text(
            f"✅ *Short link ready!*\n\n"
            f"🔗 Short: `{short}`\n"
            f"📍 Original: `{preview}`\n\n"
            f"_Tap the short link to copy. via {service}_",
            reply_markup=main_menu(),
            parse_mode="Markdown",
        )
    except Exception as e:
        try:
            await status.delete()
        except Exception:
            pass
        log.error(f"Shorten failed: {e}")
        await update.message.reply_text(f"❌ Failed: {e}", reply_markup=main_menu())
    finally:
        context.user_data.pop("mode", None)

# ============================================================
# Main
# ============================================================
def main():
    token = os.environ.get("BOT_TOKEN")
    if not token:
        log.critical("BOT_TOKEN env var missing!")
        return

    threading.Thread(target=run_health_server, daemon=True).start()

    app = Application.builder().token(token).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CallbackQueryHandler(menu_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    log.info("URL Bot is running...")
    app.run_polling()

if __name__ == "__main__":
    main()
