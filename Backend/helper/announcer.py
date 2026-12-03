from asyncio import create_task
from datetime import datetime
import re
from typing import Optional

from pyrogram.enums import ParseMode
from pyrogram.errors import FloodWait, MessageDeleteForbidden, MessageIdInvalid
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from Backend import db
from Backend.helper.settings_manager import SettingsManager
from Backend.logger import LOGGER
from Backend.pyrofork.bot import StreamBot, get_streambot_url


#----- Accept either a numeric channel id (-100...) or an @username
def _resolve_chat(value: str):
    value = str(value or "").strip()
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        return value


def _claim_key(media_type: str, tmdb_id, season_number: Optional[int] = None) -> str:
    if media_type == "tv" and season_number is not None:
        return f"{media_type}:{tmdb_id}:s{season_number}"
    return f"{media_type}:{tmdb_id}"


#----- Atomically claim a title (or TV season) so it is announced at most once; returns True if newly claimed
async def _claim(media_type: str, tmdb_id, season_number: Optional[int] = None) -> bool:
    if not tmdb_id:
        return False
    result = await db.dbs["tracking"]["announced"].update_one(
        {"_id": _claim_key(media_type, tmdb_id, season_number)},
        {"$setOnInsert": {"at": datetime.utcnow()}},
        upsert=True,
    )
    return result.upserted_id is not None


async def _store_announcement_msg(
    media_type: str, tmdb_id, chat_id, message_id: int, season_number: Optional[int] = None
) -> None:
    if not tmdb_id or not message_id:
        return
    try:
        await db.dbs["tracking"]["announced"].update_one(
            {"_id": _claim_key(media_type, tmdb_id, season_number)},
            {"$set": {"chat_id": chat_id, "message_id": message_id, "at": datetime.utcnow()}},
            upsert=True,
        )
    except Exception as e:
        LOGGER.warning(f"Failed to store announcement message id: {e}")


def _build_caption(info: dict) -> str:
    is_tv = info.get("media_type") == "tv"
    title = info.get("title") or "Unknown"
    header = f"{'📺' if is_tv else '🎬'} <b>{title}</b>"
    if info.get("year"):
        header += f" ({info['year']})"

    type_line = f"🗂 <b>Type:</b> {'Series' if is_tv else 'Movie'}"
    season_num = info.get("season_number")
    if is_tv and season_num is not None:
        type_line += f" · Season {season_num}"

    lines = [header, "", type_line]
    if info.get("rate"):
        try:
            lines.append(f"⭐ <b>Rating:</b> {round(float(info['rate']), 1)}")
        except (TypeError, ValueError):
            pass
    genres = info.get("genres") or []
    if genres:
        lines.append(f"🎭 <b>Genres:</b> {', '.join(genres[:4])}")
    if info.get("quality"):
        lines.append(f"📶 <b>Quality:</b> {info['quality']}")

    desc = (info.get("description") or "").strip()
    if desc:
        if len(desc) > 320:
            desc = desc[:317].rstrip() + "..."
        lines += ["", f"<i>{desc}</i>"]
    return "\n".join(lines)


def _build_markup(info: dict):
    rows = []
    base = SettingsManager.current().base_url
    imdb_id = str(info.get("imdb_id") or "").strip()
    stremio_type = "series" if info.get("media_type") == "tv" else "movie"
    if base and imdb_id:
        rows.append([
            InlineKeyboardButton("▶️ Stremio", url=f"{base}/open/stremio/{stremio_type}/{imdb_id}"),
            InlineKeyboardButton("📱 Nuvio", url=f"{base}/open/nuvio/{stremio_type}/{imdb_id}"),
        ])
    bot_url = get_streambot_url()
    if bot_url and bot_url != "https://t.me/":
        rows.append([InlineKeyboardButton("🤖 Get Addon", url=bot_url)])
    return InlineKeyboardMarkup(rows) if rows else None


async def _announce(info: dict) -> None:
    settings = SettingsManager.current()
    chat = _resolve_chat(settings.announcement_channel)
    if not settings.announce_new_content or chat is None:
        return
    media_type = info.get("media_type")
    tmdb_id = info.get("tmdb_id")
    season_number = info.get("season_number") if media_type == "tv" else None
    if not await _claim(media_type, tmdb_id, season_number):
        return

    caption = _build_caption(info)
    poster = info.get("backdrop") or info.get("poster")
    markup = _build_markup(info)

    try:
        sent = None
        if poster:
            try:
                sent = await StreamBot.send_photo(chat, poster, caption=caption,
                                           parse_mode=ParseMode.HTML, reply_markup=markup)
            except FloodWait:
                raise
            except Exception:
                sent = None
        if sent is None:
            sent = await StreamBot.send_message(chat, caption, parse_mode=ParseMode.HTML,
                                     reply_markup=markup, disable_web_page_preview=True)
        if sent is not None:
            await _store_announcement_msg(media_type, tmdb_id, chat, sent.id, season_number)
    except FloodWait as e:
        LOGGER.warning(f"Announcement FloodWait for {e.value}s")
    except Exception as e:
        LOGGER.error(f"Announcement failed for '{info.get('title')}': {e}")


#----- Fire-and-forget announcement for a freshly added title or TV season
def announce_new_media(info: dict) -> None:
    try:
        create_task(_announce(dict(info)))
    except RuntimeError:
        LOGGER.warning("Announcement skipped: no running event loop.")


#----- Delete the announcement message(s) when media or a season is removed from the library
async def delete_announcement(media_type: str, tmdb_id, season_number: Optional[int] = None) -> None:
    if not tmdb_id:
        return
    coll = db.dbs["tracking"]["announced"]
    docs = []
    if media_type == "tv" and season_number is None:
        pattern = f"^tv:{re.escape(str(tmdb_id))}(?::s\\d+)?$"
        try:
            docs = await coll.find({"_id": {"$regex": pattern}}).to_list(None)
            if docs:
                await coll.delete_many({"_id": {"$in": [d["_id"] for d in docs]}})
        except Exception as e:
            LOGGER.warning(f"Failed to lookup announcements for tv:{tmdb_id}: {e}")
            return
    else:
        key = _claim_key(media_type, tmdb_id, season_number)
        try:
            doc = await coll.find_one_and_delete({"_id": key})
            if doc:
                docs = [doc]
        except Exception as e:
            LOGGER.warning(f"Failed to lookup announcement for {key}: {e}")
            return

    for doc in docs:
        key = doc.get("_id")
        chat_id = doc.get("chat_id")
        message_id = doc.get("message_id")
        if not chat_id or not message_id:
            continue
        try:
            await StreamBot.delete_messages(chat_id, message_id)
            LOGGER.info(f"Deleted announcement message {message_id} for {key}")
        except (MessageDeleteForbidden, MessageIdInvalid) as e:
            LOGGER.warning(f"Could not delete announcement {message_id} for {key}: {e}")
        except FloodWait as e:
            LOGGER.warning(f"FloodWait deleting announcement for {key}: {e.value}s")
        except Exception as e:
            LOGGER.warning(f"Failed to delete announcement message for {key}: {e}")


def delete_announcement_async(media_type: str, tmdb_id, season_number: Optional[int] = None) -> None:
    try:
        create_task(delete_announcement(media_type, tmdb_id, season_number))
    except RuntimeError:
        LOGGER.warning("Announcement delete skipped: no running event loop.")
