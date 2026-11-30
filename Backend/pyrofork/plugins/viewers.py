import html
from datetime import datetime, timezone

from pyrogram import Client, filters
from pyrogram.enums import ParseMode
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from Backend.config import Telegram
from Backend.helper.analytics import get_activity_overview
from Backend.helper.settings_manager import SettingsManager
from Backend.logger import LOGGER


def _is_admin(user_id: int) -> bool:
    if not user_id:
        return False
    if Telegram.OWNER_ID and int(user_id) == int(Telegram.OWNER_ID):
        return True
    approvers = SettingsManager.current().approver_ids or []
    return int(user_id) in approvers


def _code_to_flag(code: str) -> str:
    """Converts a two-letter country code into an emoji flag."""
    if not code or len(code) != 2:
        return "🌐"
    try:
        return "".join(chr(127397 + ord(c)) for c in code.upper())
    except Exception:
        return "🌐"


def _time_ago(iso_str: str) -> str:
    if not iso_str:
        return "recently"
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        now = datetime.now(timezone.utc)
        diff = max(0, int((now - dt).total_seconds()))
        if diff < 60:
            return f"{diff}s ago"
        m = diff // 60
        if m < 60:
            return f"{m}m ago"
        h = m // 60
        if h < 24:
            return f"{h}h ago"
        d = h // 24
        return f"{d}d ago"
    except Exception:
        return "recently"


async def build_viewers_message() -> tuple[str, InlineKeyboardMarkup]:
    """Builds the rich text viewers message using Telegram expandable blockquotes."""
    # Query up to 60 users so all active users are included
    data = await get_activity_overview(page=1, per_page=60)
    users = data.get("users", [])
    online_count = data.get("online_count", 0)
    total_registered = data.get("total", len(users))

    # Filter to only users who are currently online
    online_users = [u for u in users if u.get("online")]

    lines = [
        "👥 <b>TeleStremio Live Viewers</b>",
        f"🟢 <b>Online:</b> <code>{len(online_users)} active</code> · 📁 <b>Total Registered:</b> <code>{total_registered}</code>\n",
    ]

    if not online_users:
        lines.append(
            "<blockquote>\n"
            "⚪️ <b>No Active Streams</b>\n"
            "All streamers are currently idle. Activity will show up here as soon as someone starts streaming.\n"
            "</blockquote>"
        )
    else:
        for u in online_users:
            name = html.escape(u.get("name") or "Unknown")
            is_proxy = u.get("proxy", False)
            route_tag = "🔴 [VPN]" if is_proxy else "🟢 [Direct]"
            title = html.escape(u.get("now_playing") or u.get("last_title") or "Streaming Media")
            ago = _time_ago(u.get("last_active"))
            streams = u.get("streams", 0)
            flag = _code_to_flag(u.get("country_code", ""))
            country = html.escape(u.get("country") or "")
            city = html.escape(u.get("city") or "")
            loc = f"{city}, {country}".strip(", ") or "Unknown Location"
            app = html.escape(u.get("app") or "App")
            device = html.escape(u.get("device") or "")
            client_info = f"{app} ({device})" if device and device != app else app

            card = (
                "<blockquote expandable>\n"
                f"<b>{name}</b>  <code>{route_tag}</code>\n"
                f"🎬 <b>{title}</b>\n"
                f"⏱ <code>{ago}</code> · 🎬 <code>{streams} streams</code>\n"
                f"{flag} <code>{loc}</code>\n"
                f"📱 <code>{client_info}</code>\n"
                "</blockquote>"
            )
            lines.append(card)

    keyboard = InlineKeyboardMarkup(
        [[InlineKeyboardButton("🔄 Refresh Viewers", callback_data="refresh_viewers")]]
    )

    return "\n".join(lines), keyboard


@Client.on_message(filters.command("viewers") & filters.private)
async def viewers_command(client: Client, message: Message):
    if not _is_admin(message.from_user.id):
        return

    text, reply_markup = await build_viewers_message()
    await message.reply_text(
        text,
        reply_markup=reply_markup,
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )


@Client.on_callback_query(filters.regex(r"^refresh_viewers$"))
async def refresh_viewers_callback(client: Client, callback_query: CallbackQuery):
    if not _is_admin(callback_query.from_user.id):
        await callback_query.answer("⚠️ Unauthorized", show_alert=True)
        return

    try:
        text, reply_markup = await build_viewers_message()
        # Avoid exception if content hasn't changed
        if callback_query.message and callback_query.message.text:
            try:
                await callback_query.message.edit_text(
                    text,
                    reply_markup=reply_markup,
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                )
            except Exception as exc:
                if "message is not modified" not in str(exc).lower():
                    LOGGER.debug(f"[Viewers] Edit message error: {exc}")
        await callback_query.answer("🔄 Updated!")
    except Exception as e:
        LOGGER.error(f"[Viewers] Callback error: {e}")
        await callback_query.answer("Error refreshing viewers.", show_alert=False)
