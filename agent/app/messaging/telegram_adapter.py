"""Telegram front-end (long-polling), started non-blocking so it can run
alongside other adapters in one event loop."""
from __future__ import annotations

import asyncio
import datetime as dt
import functools
import logging
import posixpath
import re

import telegramify_markdown
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TimedOut
from telegram.ext import (
    Application,
    ApplicationBuilder,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    MessageReactionHandler,
    TypeHandler,
    filters,
)
from telegram.request import HTTPXRequest

from app import egress, practice, reflect, russian, threads, voice
from app.config import settings
from app.messaging.dispatch import chunk, handle_turn
from app.tools import files

log = logging.getLogger(__name__)

PLATFORM = "telegram"
_LIMIT = 4096
# Convert originals in sub-limit slices: MarkdownV2 escaping inflates length, so
# leave headroom below the 4096 hard cap so a converted chunk still fits.
_CHUNK = 3500
# Telegram's "typing…" indicator lasts ~5s; refresh a bit faster than that.
_TYPING_REFRESH = 4.0
# Longest side of the photo variant sent to the model. Telegram already keeps
# downscaled copies (~1280 is the usual largest), so no local resizing needed.
# Each image is also stored in the thread, so smaller keeps history cheaper.
_PHOTO_MAX_SIDE = 1280
# Bot API getFile refuses anything larger.
_DOWNLOAD_MAX = 20 * 1024 * 1024
_UNSAFE_NAME = re.compile(r'[<>:"|?*\x00-\x1f]')


def _authorized(update: Update) -> bool:
    user = update.effective_user
    return bool(user and user.id in settings.allowed_telegram_user_ids)


class ContactsOnlyRequest(HTTPXRequest):
    """Lockdown: refuses any Bot API call aimed at a chat that isn't an approved
    contact's private chat (whose id is the user's id), whatever code made it."""

    def __init__(self, allowed: frozenset[int], **kw):
        super().__init__(**kw)
        self._allowed = {str(i) for i in allowed}

    async def do_request(self, url, method, request_data=None, **kw):
        chat = request_data.parameters.get("chat_id") if request_data else None
        if chat is not None and str(chat) not in self._allowed:
            raise Forbidden(f"lockdown: chat {chat} is not an approved contact")
        return await super().do_request(url, method, request_data=request_data, **kw)


async def _contacts_only(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Lockdown: drop everything but private chats with approved contacts."""
    chat = update.effective_chat
    if not _authorized(update) or not chat or chat.id != update.effective_user.id:
        log.info("lockdown: dropped Telegram update from %s", update.effective_user)
        raise ApplicationHandlerStop


def _ctx(context: ContextTypes.DEFAULT_TYPE):
    return context.application.bot_data["ctx"]


async def _start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _authorized(update):
        return
    await update.message.reply_text(
        f"Hi — I'm {settings.agent_name}. Send me anything. "
        "Commands: /reset, /whoami, /help."
    )


async def _help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _authorized(update):
        return
    await update.message.reply_text(
        "I search the web, run code in a sandbox, and remember things about you "
        "across conversations (with semantic recall).\n\n"
        "/reset — fresh conversation (keeps long-term memory)\n"
        "/whoami — your Telegram user id\n"
        "/deliberate <question> — best-of-N answer for hard questions "
        "(or start any message with the word \"deliberate\")\n"
        "/practice on|off|now|status — nightly skill drills\n"
        "/feedback [+|-] <text> — tell me what was good/wrong (reply to a message to target it; 👍/👎 reactions work too)\n"
        "/reflect on|off|now|log|undo — learn from your feedback\n"
        "/russian on|off|now|stop|status — spoken Russian practice (voice notes)\n"
        "/egress open [30m|2h|1d|forever]|close|review — open the network sandbox, lock it, "
        "whitelist what got through (approvers only)\n"
        "Send a voice note any time and I'll answer out loud.\n"
        "/help — this message"
    )


async def _whoami(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        f"platform=telegram user_id={update.effective_user.id} "
        f"authorized={_authorized(update)}"
    )


async def _reset(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _authorized(update):
        return
    await threads.reset(_ctx(context).pool, PLATFORM, update.effective_chat.id)
    await update.message.reply_text("Fresh conversation started.")


async def _practice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _authorized(update):
        return
    msg = await practice.command(
        _ctx(context).pool, PLATFORM, str(update.effective_user.id),
        str(update.effective_chat.id), " ".join(context.args or []),
    )
    await update.message.reply_text(msg)


async def _russian(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _authorized(update):
        return
    if not voice.enabled():
        await update.message.reply_text(
            "Russian practice needs the voice service (set VOICE_URL and start the 'voice' profile)."
        )
        return
    msg = await russian.command(
        _ctx(context).pool, PLATFORM, str(update.effective_user.id),
        str(update.effective_chat.id), " ".join(context.args or []),
    )
    await update.message.reply_text(msg)


async def _feedback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _authorized(update):
        return
    replied = update.message.reply_to_message
    msg = await reflect.feedback_command(
        _ctx(context).pool, f"{PLATFORM}:{update.effective_user.id}", update.effective_chat.id,
        " ".join(context.args or []), replied.message_id if replied else None,
    )
    await update.message.reply_text(msg)


async def _reflect(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _authorized(update):
        return
    ctx = _ctx(context)
    msg = await reflect.command(
        ctx.pool, ctx.store, PLATFORM, str(update.effective_user.id),
        str(update.effective_chat.id), " ".join(context.args or []),
    )
    await update.message.reply_text(msg)


async def _on_reaction(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """👍/👎 on a bot reply becomes feedback for the turn that produced it."""
    r = update.message_reaction
    if not r or not r.user or r.user.id not in settings.allowed_telegram_user_ids:
        return
    rating = reflect.reaction_rating(getattr(x, "emoji", "") for x in r.new_reaction)
    if not rating:
        return
    pool, uid = _ctx(context).pool, f"{PLATFORM}:{r.user.id}"
    turn = await reflect.find_turn(pool, uid, r.chat.id, r.message_id)
    if turn is not None:
        await reflect.add_feedback(pool, uid, turn, rating)


async def _send(target, text: str, *, parse_mode=None):
    """Send one message, retrying transient Telegram network hiccups instead of
    letting a flaky send bubble up as a failed turn. `target` is a Message to
    reply to, or a send coroutine (e.g. bot.send_message bound to a chat)."""
    send = target.reply_text if isinstance(target, Message) else target
    for attempt in range(3):
        try:
            return await send(text, parse_mode=parse_mode)
        except RetryAfter as exc:
            await asyncio.sleep(getattr(exc, "retry_after", 1) + 0.5)
        except (TimedOut, NetworkError):
            if attempt == 2:
                raise
            await asyncio.sleep(1.0 * (attempt + 1))


async def _reply_markdown(message, text: str) -> list[int]:
    """Render the agent's Markdown as Telegram MarkdownV2, converting per chunk
    so each message is self-contained. If Telegram rejects the entities (or the
    message is too long), fall back to sending that chunk as plain text.
    Returns the sent message ids."""
    ids = []
    for raw in chunk(text, _CHUNK):
        try:
            md = telegramify_markdown.markdownify(raw)
            sent = await _send(message, md, parse_mode=ParseMode.MARKDOWN_V2)
        except BadRequest:
            log.warning("MarkdownV2 rejected by Telegram; sending plain text")
            sent = await _send(message, raw)
        if sent is not None and getattr(sent, "message_id", None) is not None:
            ids.append(sent.message_id)
    return ids


async def _keep_typing(bot, chat_id: int, stop: asyncio.Event,
                       action: str = ChatAction.TYPING) -> None:
    """Refresh the 'typing…' indicator until stopped, so long turns don't look
    dead while the model is still generating."""
    while not stop.is_set():
        try:
            await bot.send_chat_action(chat_id=chat_id, action=action)
        except Exception:  # noqa: BLE001 - the indicator is best-effort
            pass
        try:
            await asyncio.wait_for(stop.wait(), timeout=_TYPING_REFRESH)
        except asyncio.TimeoutError:
            pass


def _friendly_error(exc: Exception) -> str:
    name = type(exc).__name__.lower()
    if "timeout" in name or "timed out" in str(exc).lower():
        return (
            "The model went quiet for too long (or hit the hard time ceiling), so "
            "I stopped waiting. Try again, or send a shorter request. (Admins: "
            "tune LLM_STREAM_IDLE_TIMEOUT / LLM_HARD_TIMEOUT.)"
        )
    return f"Something went wrong: {exc}"


async def _speak(send_voice, reply) -> bool:
    """Send the reply as a voice note. False if it couldn't (caller sends text)."""
    spoken = voice.speakable(reply.text)
    if not spoken or len(spoken) > settings.voice_max_chars:
        return False
    try:
        await send_voice(voice=await voice.synthesize(spoken, reply.speed))
        return True
    except Exception:  # noqa: BLE001 - fall back to text rather than lose the reply
        log.exception("TTS failed; sending text instead")
        return False


async def send_attachment(bot, chat_id, att) -> None:
    """Upload one agent attachment with the matching Bot API method."""
    caption = att.caption[:1024] or None
    if att.kind == "photo":
        await bot.send_photo(chat_id, photo=att.data, caption=caption)
    elif att.kind == "voice":
        await bot.send_voice(chat_id, voice=att.data, caption=caption)
    elif att.kind == "audio":
        await bot.send_audio(chat_id, audio=att.data, filename=att.filename, caption=caption)
    elif att.kind == "video":
        await bot.send_video(chat_id, video=att.data, filename=att.filename, caption=caption)
    else:
        await bot.send_document(chat_id, document=att.data, filename=att.filename, caption=caption)


async def _deliver(message, send_photo, reply, send_voice=None, send_file=None) -> list[int]:
    """Send the reply (as a voice note when requested and possible, plus the
    text unless transcripts are off), then each generated image as a photo and
    each attachment the agent queued. Returns the text message ids."""
    ids: list[int] = []
    spoke = bool(reply.voice and send_voice and voice.enabled() and await _speak(send_voice, reply))
    if (reply.text or not (reply.images or reply.files)) and not (spoke and not settings.voice_transcripts):
        ids = await _reply_markdown(message, reply.text)
    for data in reply.images:
        await send_photo(photo=data)
    for att in reply.files if send_file else ():
        try:
            await send_file(att)
        except Exception as exc:  # noqa: BLE001 - one bad file shouldn't drop the rest
            log.exception("failed to send attachment %s", att.filename)
            await _send(message, f"Couldn't send {att.filename}: {exc}")
    return ids


def pick_photo(sizes, max_side: int = _PHOTO_MAX_SIDE):
    """The largest variant whose longest side fits `max_side`, else the
    smallest one available."""
    fits = [s for s in sizes if max(s.width, s.height) <= max_side]
    if fits:
        return max(fits, key=lambda s: s.width * s.height)
    return min(sizes, key=lambda s: s.width * s.height)


async def _run_turn(update: Update, context: ContextTypes.DEFAULT_TYPE,
                    text: str, images=(), *, spoken: bool = False) -> None:
    ctx = _ctx(context)
    chat_id = update.effective_chat.id
    # An active Russian session takes over the chat: its own thread, spoken replies.
    thread = await russian.route(ctx.pool, PLATFORM, chat_id) if voice.enabled() else None
    if thread:
        text = russian.user_turn(text, voice=spoken)
    talk = spoken or bool(thread)
    stop = asyncio.Event()
    action = ChatAction.RECORD_VOICE if talk else ChatAction.TYPING
    typing = asyncio.create_task(_keep_typing(context.bot, chat_id, stop, action))
    try:
        reply = await handle_turn(
            ctx, PLATFORM, update.effective_user.id, chat_id, text, images=images, thread=thread
        )
        reply.voice = talk
        reply.speed = settings.russian_speed if thread else 1.0
    except Exception as exc:  # noqa: BLE001
        log.exception("agent failed")
        await _send(update.message, _friendly_error(exc))
        return
    finally:
        stop.set()
        await typing

    ids = await _deliver(update.message, update.message.reply_photo, reply, update.message.reply_voice,
                         functools.partial(send_attachment, context.bot, chat_id))
    if not thread:
        try:
            await reflect.record_turn(ctx.pool, f"{PLATFORM}:{update.effective_user.id}", chat_id,
                                      text, reply.text, ids)
        except Exception:  # noqa: BLE001 - logging feedback context must never break a reply
            log.exception("failed to record turn")


async def _on_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _authorized(update):
        log.info("Ignoring Telegram message from %s", update.effective_user)
        return
    text = (update.message.text or "").strip()
    if not text:
        return
    await _run_turn(update, context, text)


async def _on_deliberate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    # Commands skip _on_message; pass the full "/deliberate ..." text through.
    if not _authorized(update):
        return
    await _run_turn(update, context, (update.message.text or "").strip())


async def _on_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _authorized(update):
        log.info("Ignoring Telegram photo from %s", update.effective_user)
        return
    if not settings.llm_vision:
        await _send(update.message, "I can't see images right now (LLM_VISION is off).")
        return
    size = pick_photo(update.message.photo)
    file = await context.bot.get_file(size.file_id)
    data = bytes(await file.download_as_bytearray())
    await _run_turn(update, context, (update.message.caption or "").strip(), [data])


def inbox_path(filename: str | None, day: dt.date) -> str:
    name = _UNSAFE_NAME.sub("_", posixpath.basename((filename or "").replace("\\", "/"))).strip()
    return f"/workspace/inbox/{day.isoformat()}/{name if name not in ('', '.', '..') else 'file'}"


def document_note(path: str, size: int, mime: str | None, caption: str) -> str:
    human = f"{size / 1024 / 1024:.1f} MB" if size >= 1024 * 1024 else f"{max(size // 1024, 1)} KB"
    note = f"[The user sent a file, saved at {path} ({human}{', ' + mime if mime else ''}).]"
    return f"{note}\n\n{caption}" if caption else note


async def save_incoming(bot, document, day: dt.date) -> str:
    """Download a Telegram document into the sandbox inbox; returns its path."""
    if (document.file_size or 0) > _DOWNLOAD_MAX:
        raise ValueError("That file is too big: Telegram bots can only download files up to 20 MB.")
    file = await bot.get_file(document.file_id)
    data = bytes(await file.download_as_bytearray())
    path = inbox_path(document.file_name, day)
    await files.write_sandbox_file(path, data)
    return path


async def _on_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _authorized(update):
        log.info("Ignoring Telegram document from %s", update.effective_user)
        return
    doc = update.message.document
    try:
        path = await save_incoming(context.bot, doc, dt.datetime.now(settings.scheduler_tz()).date())
    except ValueError as exc:
        await _send(update.message, str(exc))
        return
    except Exception as exc:  # noqa: BLE001
        log.exception("saving document failed")
        await _send(update.message, f"I couldn't save that file: {exc}")
        return
    caption = (update.message.caption or "").strip()
    await _run_turn(update, context, document_note(path, doc.file_size or 0, doc.mime_type, caption))


async def _on_voice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _authorized(update):
        log.info("Ignoring Telegram voice note from %s", update.effective_user)
        return
    if not voice.enabled():
        await _send(update.message, "I can't listen to voice notes right now (VOICE_URL is not set).")
        return
    media = update.message.voice or update.message.audio
    file = await context.bot.get_file(media.file_id)
    data = bytes(await file.download_as_bytearray())
    await context.bot.send_chat_action(chat_id=update.effective_chat.id, action=ChatAction.TYPING)
    since = egress.now()
    try:
        text = await voice.transcribe(data)
    except Exception as exc:  # noqa: BLE001
        log.exception("transcription failed")
        blocked = await egress.blocked_since(_ctx(context).pool, since, ("voice",))
        if blocked:
            await _run_turn(update, context, egress.voice_blocked_prompt(blocked), spoken=True)
            return
        await _send(update.message, f"I couldn't transcribe that: {exc}")
        return
    if not text:
        await _send(update.message, "I couldn't hear anything in that voice note. Try again?")
        return
    await _run_turn(update, context, text, spoken=True)


_EGRESS_BUTTONS = (("once", "Allow 15 min"), ("always", "Allow always"), ("deny", "Deny"))
_EGRESS_DONE = {"once": "approved for 15 minutes", "always": "approved (always)", "deny": "denied"}


def approval_keyboard(request_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(label, callback_data=f"egress:{request_id}:{a}")
                                  for a, label in _EGRESS_BUTTONS]])


def parse_egress_callback(data: str) -> tuple[int, str] | None:
    parts = (data or "").split(":")
    if len(parts) != 3 or parts[0] != "egress" or not parts[1].isdigit() or parts[2] not in _EGRESS_DONE:
        return None
    return int(parts[1]), parts[2]


async def notify_egress_request(app: Application, req: dict) -> None:
    text = egress.format_request(req)
    for uid in settings.egress_approver_ids:
        try:
            await app.bot.send_message(uid, text, reply_markup=approval_keyboard(req["id"]))
        except Exception:  # noqa: BLE001 - one unreachable approver shouldn't block the rest
            log.exception("egress approval DM to %s failed", uid)


async def notify_egress_text(app: Application, text: str) -> None:
    for uid in settings.egress_approver_ids:
        try:
            await app.bot.send_message(uid, text)
        except Exception:  # noqa: BLE001
            log.exception("egress alert DM to %s failed", uid)


async def _egress(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    if uid not in settings.egress_approver_ids:
        await update.message.reply_text("Only egress approvers (EGRESS_APPROVER_IDS) can change egress.")
        return
    arg = " ".join(context.args or [])
    if arg.strip().lower() != "review":
        await update.message.reply_text(await egress.mode_command(_ctx(context).pool, arg, f"telegram:{uid}"))
        return
    rows = await egress.seen(_ctx(context).pool)
    if not rows:
        await update.message.reply_text("Nothing let through by open mode is waiting for review.")
        return
    for r in rows:
        await update.message.reply_text(
            f"Let through while open #{r['id']}: {r['source']} → {r['host']}:{r['port']} "
            f"({r['attempts']} connection{'s' if r['attempts'] != 1 else ''})",
            reply_markup=approval_keyboard(r["id"]))


async def _on_egress_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if q.from_user.id not in settings.egress_approver_ids:
        await q.answer("Not an egress approver.", show_alert=True)
        return
    parsed = parse_egress_callback(q.data)
    if parsed is None:
        await q.answer("Unknown action.")
        return
    rid, action = parsed
    if settings.egress_lockdown and action != "deny":
        await q.answer("Egress is in lockdown; nothing can be approved.", show_alert=True)
        return
    done = await egress.decide(_ctx(context).pool, rid, action, f"telegram:{q.from_user.id}")
    await q.answer()
    status = _EGRESS_DONE[action] if done else "already decided elsewhere"
    await q.edit_message_text(f"{q.message.text}\n\n→ {status}")


def _build(ctx) -> Application:
    builder = ApplicationBuilder().token(settings.telegram_bot_token)
    if settings.egress_proxy:  # must precede .request()
        builder = builder.get_updates_proxy(settings.egress_proxy)
    # Generous HTTP timeouts so sending replies (or a slow Bot API) doesn't
    # surface as a failed turn under load.
    if settings.egress_lockdown:
        builder = builder.request(ContactsOnlyRequest(
            settings.allowed_telegram_user_ids, connection_pool_size=256, proxy=settings.egress_proxy or None,
            connect_timeout=30, read_timeout=30, write_timeout=30, pool_timeout=30))
    else:
        builder = builder.connect_timeout(30).read_timeout(30).write_timeout(30).pool_timeout(30)
        if settings.egress_proxy:
            builder = builder.proxy(settings.egress_proxy)
    app = builder.build()
    app.bot_data["ctx"] = ctx
    if settings.egress_lockdown:
        app.add_handler(TypeHandler(Update, _contacts_only), group=-1)
    app.add_handler(CommandHandler("start", _start))
    app.add_handler(CommandHandler("help", _help))
    app.add_handler(CommandHandler("whoami", _whoami))
    app.add_handler(CommandHandler("reset", _reset))
    app.add_handler(CommandHandler("practice", _practice))
    app.add_handler(CommandHandler("russian", _russian))
    app.add_handler(CommandHandler("deliberate", _on_deliberate))
    app.add_handler(CommandHandler("feedback", _feedback))
    app.add_handler(CommandHandler("reflect", _reflect))
    app.add_handler(CommandHandler("egress", _egress))
    app.add_handler(MessageReactionHandler(_on_reaction))
    app.add_handler(CallbackQueryHandler(_on_egress_callback, pattern=r"^egress:"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, _on_message))
    app.add_handler(MessageHandler(filters.PHOTO, _on_photo))
    app.add_handler(MessageHandler(filters.VOICE | filters.AUDIO, _on_voice))
    app.add_handler(MessageHandler(filters.Document.ALL, _on_document))
    return app


async def start(ctx) -> Application:
    app = _build(ctx)
    await app.initialize()
    await app.start()
    await app.updater.start_polling(allowed_updates=Update.ALL_TYPES)
    log.info("Telegram adapter polling. Authorized: %s",
             sorted(settings.allowed_telegram_user_ids))
    return app


async def send(app: Application, chat_id, reply) -> None:
    """Deliver an unprompted reply (e.g. a scheduled task's result)."""
    await _deliver(
        functools.partial(app.bot.send_message, int(chat_id)),
        functools.partial(app.bot.send_photo, int(chat_id)),
        reply,
        functools.partial(app.bot.send_voice, int(chat_id)),
        functools.partial(send_attachment, app.bot, int(chat_id)),
    )


async def stop(app: Application) -> None:
    try:
        await app.updater.stop()
        await app.stop()
        await app.shutdown()
    except Exception:  # noqa: BLE001
        log.exception("telegram shutdown error")
