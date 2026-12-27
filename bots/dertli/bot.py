#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Created by Erion Nezha — © 2026 All rights reserved
"""
Dertli Bot — versioni Telegram 💬
Thin client mbi funksionin Netlify: dërgon mesazhin e përdoruesit me POST
në https://dertlibot.netlify.app/.netlify/functions/chat dhe kthen përgjigjen.

RREGULLA:
  - Kurrë mos i zbulo përdoruesit provider-in (CodeCraft/Gemini) —
    boti sillet thjesht si Dertli Bot.
  - Funksioni ka rate limit 30 kërkesa/orë për IP dhe të gjithë userët e
    Telegramit ndajnë IP-në e serverit. Prandaj zbatohet:
      • cooldown 25 sekonda për çdo përdorues
      • maksimum ~25 mesazhe/orë për çdo përdorues
    me mesazh miqësor në shqip kur kufiri kapet.

Sekreti merret VETËM nga variabla e ambientit:
  DERTLI_TG_TOKEN — token-i nga @BotFather (i detyrueshëm)
Kurrë mos shkruaj token-in në kod apo file.
"""
import asyncio
import json
import logging
import math
import os
import time
from datetime import datetime, timezone

import httpx
from telegram import Update
from telegram.constants import ChatAction
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from telegram.request import HTTPXRequest

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("dertli-tg")
logging.getLogger("httpx").setLevel(logging.WARNING)

# Fortësi ndaj ambientit: httpx thyhet me hyrje IPv6 si [::1] në no_proxy,
# dhe proxy-ja e daljes bën TLS-interception (duhet CA-ja e saj).
for _var in ("no_proxy", "NO_PROXY"):
    _val = os.environ.get(_var, "")
    if "[" in _val:
        os.environ[_var] = ",".join(p for p in _val.split(",") if "[" not in p)
_CA = os.environ.get("SSL_CERT_FILE", "")
# 2026-12-24: Botkeep egress drejt api.telegram.org varej në nisje
# (getMe TimedOut për të tre botët, ndërsa token-at/webhook-ët ishin OK
# nga jashtë). Transport-i detyron IPv4 (local_address 0.0.0.0) — rruga
# IPv6 e host-it të përbashkët është kandidati kryesor i varjes — dhe
# retries=2 për lidhjen. CA-ja e proxy-t (nëse ka) shkon te transport-i.
try:
    import httpx as _httpx
    _HTTPX_KWARGS = {"transport": _httpx.AsyncHTTPTransport(
        verify=_CA if _CA and os.path.isfile(_CA) else True,
        local_address="0.0.0.0", retries=2)}
except Exception:
    _HTTPX_KWARGS = {"verify": _CA} if _CA and os.path.isfile(_CA) else {}

BASE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE, "data")
os.makedirs(DATA_DIR, exist_ok=True)

TOKEN = os.environ.get("DERTLI_TG_TOKEN", "").strip()
CHAT_URL = "https://dertlibot.netlify.app/.netlify/functions/chat"

# Kufijtë tanë (më striktë se 30/orë e funksionit, sepse IP-ja ndahet):
COOLDOWN_S = 25          # sekonda midis dy mesazheve të të njëjtit user
HOURLY_MAX = 25          # mesazhe maksimum për user brenda 1 ore
GLOBAL_HOURLY_MAX = 28   # funksioni Netlify: 30/orë për IP; IP-ja ndahet
                         # nga të gjithë, prandaj buxhet global nën kufi
HISTORY_MAX = 10         # ruajmë max 10 mesazhe histori për kontekst
MSG_MAX_LEN = 1500       # funksioni pret mesazhe deri ~2000 karaktere

HIST_FILE = os.path.join(DATA_DIR, "history.json")
LIMITS_FILE = os.path.join(DATA_DIR, "limits.json")

SYSTEM_PROMPT = (
    "Je Dertli Bot, një asistent virtual miqësor dhe i dobishëm. "
    "Përgjigju gjithmonë në gjuhën shqipe, qartë dhe shkurt. "
    "Nëse nuk e di diçka, thuaje sinqerisht. "
    "Kurrë mos përmend se cili shërbim AI po përgjigjet pas skenave."
)


def _load(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else default
    except Exception:
        return default


def _save(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, path)


def _prune_limits(limits, now):
    """Hiq përdoruesit pa dërgime në orën e fundit (file-i nuk rritet pafund)."""
    for u in list(limits):
        rec = limits.get(u)
        if not isinstance(rec, dict):
            limits.pop(u, None)
            continue
        times = [t for t in rec.get("times", []) if now - t < 3600]
        if times:
            limits[u] = {"last": rec.get("last", 0), "times": times}
        else:
            limits.pop(u, None)
    return limits


def check_limits(user_id: int):
    """Kthen (ok, arsye). VETËM kontrollon — nuk konsumon kuotë.
    Kuota regjistrohet në dërgim (record_send) dhe kthehet mbrapsht
    nëse serveri gabon (unrecord_send)."""
    now = time.time()
    limits = _prune_limits(_load(LIMITS_FILE, {}), now)
    rec = limits.get(str(user_id), {"last": 0, "times": []})
    if now - rec.get("last", 0) < COOLDOWN_S:
        wait = max(1, math.ceil(COOLDOWN_S - (now - rec["last"])))
        return False, f"⏳ Prit {wait} sekonda para mesazhit tjetër, të lutem."
    if len(rec["times"]) >= HOURLY_MAX:
        return False, (
            "⏳ Ke arritur kufirin e mesazheve për këtë orë. "
            "Pusho pak dhe provo përsëri më vonë."
        )
    global_times = sum(len(r.get("times", [])) for r in limits.values())
    if global_times >= GLOBAL_HOURLY_MAX:
        return False, (
            "⏳ Shërbimi është shumë i ngarkuar këtë orë. "
            "Provo përsëri pas pak, të lutem."
        )
    return True, None


def record_send(user_id: int):
    now = time.time()
    limits = _prune_limits(_load(LIMITS_FILE, {}), now)
    rec = limits.get(str(user_id), {"last": 0, "times": []})
    rec["last"] = now
    rec["times"] = rec.get("times", []) + [now]
    limits[str(user_id)] = rec
    try:
        _save(LIMITS_FILE, limits)
    except Exception:
        log.warning("ruajtja e kufijve dështoi")


def unrecord_send(user_id: int):
    """Kthen mbrapsht kuotën e fundit (serveri gaboi, jo përdoruesi)."""
    now = time.time()
    limits = _prune_limits(_load(LIMITS_FILE, {}), now)
    rec = limits.get(str(user_id))
    if rec and rec.get("times"):
        rec["times"] = rec["times"][:-1]
        rec["last"] = rec["times"][-1] if rec["times"] else 0
        if rec["times"]:
            limits[str(user_id)] = rec
        else:
            limits.pop(str(user_id), None)
        try:
            _save(LIMITS_FILE, limits)
        except Exception:
            pass


def get_history(user_id: int):
    return _load(HIST_FILE, {}).get(str(user_id), [])


def push_history(user_id: int, role: str, content: str):
    push_exchange(user_id, [(role, content)])


def push_exchange(user_id: int, pairs):
    """Një shkrim i vetëm për çiftin pyetje/përgjigje (jo dy)."""
    hist = _load(HIST_FILE, {})
    h = hist.pop(str(user_id), [])  # pop+set: renditja = përdorimi i fundit
    if not isinstance(h, list):
        h = []
    for role, content in pairs:
        h.append({"role": role, "content": content[:MSG_MAX_LEN]})
    hist[str(user_id)] = h[-HISTORY_MAX:]
    # Cap përdoruesish: history.json nuk rritet pafund (privatësi + disk)
    while len(hist) > 1000:
        hist.pop(next(iter(hist)))
    try:
        _save(HIST_FILE, hist)
    except Exception:
        log.warning("ruajtja e historisë dështoi")


def clear_history(user_id: int):
    hist = _load(HIST_FILE, {})
    hist.pop(str(user_id), None)
    try:
        _save(HIST_FILE, hist)
    except Exception:
        log.warning("fshirja e historisë dështoi")


async def ask_dertli(history: list) -> tuple:
    """Thërret funksionin Netlify. Kthen (reply | None, error_msg | None)."""
    payload = {"messages": history, "systemPrompt": SYSTEM_PROMPT}
    try:
        # Transport-i IPv4 përdoret edhe këtu (jo vetëm te Telegrami)
        _kw = {}
        if "transport" in _HTTPX_KWARGS:
            _kw["transport"] = httpx.AsyncHTTPTransport(
                local_address="0.0.0.0", retries=1)
        elif "verify" in _HTTPX_KWARGS:
            _kw["verify"] = _HTTPX_KWARGS["verify"]
        async with httpx.AsyncClient(timeout=60.0, **_kw) as cli:
            r = await cli.post(CHAT_URL, json=payload)
    except Exception as e:
        log.warning("POST dështoi: %s", type(e).__name__)
        return None, "lidhja"
    try:
        data = r.json()
    except Exception:
        data = {}
    if r.status_code == 429:
        return None, "shume"
    if r.status_code != 200:
        log.warning("chat.js ktheu %s", r.status_code)
        return None, "gabim"
    reply = (data.get("reply") or "").strip()
    if not reply:
        return None, "bosh"
    return reply, None


FRIENDLY_ERRORS = {
    "lidhja": "😕 S'munda të lidhem dot tani. Provo përsëri pas pak.",
    "shume": "⏳ Shumë kërkesa në këtë moment — pusho pak dhe provo përsëri.",
    "gabim": "😕 Ndodhi një problem i përkohshëm. Provo përsëri pas pak.",
    "bosh": "😕 S'mora përgjigje. Provo ta riformulosh pyetjen.",
}


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(
        "👋 Përshëndetje! Unë jam <b>Dertli Bot</b> — asistenti yt virtual.\n\n"
        "Më shkruaj çfarë të duash dhe do të përgjigjem në shqip. 🇦🇱\n\n"
        "Komandat:\n"
        "• /ndihme — si të më përdorësh\n"
        "• /pastro — fshin historinë e bisedës sonë",
        parse_mode="HTML",
    )


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(
        "💡 <b>Si të më përdorësh</b>\n\n"
        "Thjesht më dërgo një mesazh — pyetje, kërkesë apo bisedë — "
        "dhe unë të përgjigjem.\n\n"
        "• Mbaj mend kontekstin e bisedës (10 mesazhet e fundit).\n"
        "• /pastro — fillon bisedë të re (harroj çfarë folëm).\n"
        "• Ka një kufi të vogël shpejtësie që të mos mbingarkohet "
        "shërbimi — nëse të del ⏳, prit pak dhe provo sërish.",
        parse_mode="HTML",
    )


async def cmd_clear(update: Update, context: ContextTypes.DEFAULT_TYPE):
    clear_history(update.effective_user.id)
    await update.effective_message.reply_text("🧹 Historia u fshi — fillojmë nga e para! Çfarë të ndihmoj?")


_WARNED = {}  # user_id -> koha e paralajmërimit të fundit (anti-spam)


async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if user is None or update.message is None:
        return
    text = (update.message.text or "").strip()
    if not text:
        return
    if len(text) > MSG_MAX_LEN:
        await update.effective_message.reply_text(
            "✂️ Mesazhi yt është pak i gjatë — provo ta shkurtosh (max ~1500 karaktere)."
        )
        return

    ok, reason = check_limits(user.id)
    if not ok:
        # Paralajmërimi i cooldown-it max 1 herë/10s për user: spam-i
        # nuk kthehet në spam përgjigjesh (flood te Telegrami).
        now = time.time()
        if now - _WARNED.get(user.id, 0) >= 10:
            _WARNED[user.id] = now
            await update.effective_message.reply_text(reason)
        return

    history = get_history(user.id) + [{"role": "user", "content": text}]
    history = history[-HISTORY_MAX:]

    async def _typing():
        try:
            while True:
                await update.message.chat.send_action(ChatAction.TYPING)
                await asyncio.sleep(4)
        except Exception:
            pass

    record_send(user.id)
    _typing_task = asyncio.create_task(_typing())
    try:
        reply, err = await ask_dertli(history)
    finally:
        _typing_task.cancel()
    if err:
        unrecord_send(user.id)
        await update.effective_message.reply_text(FRIENDLY_ERRORS[err])
        return

    push_exchange(user.id, [("user", text), ("assistant", reply)])
    # Telegram-i pret max 4096 karaktere — ndaj në kufi rreshti kur mundet
    while len(reply) > 4000:
        cut = reply.rfind("\n", 2000, 4000)
        cut = cut if cut > 0 else 4000
        await update.effective_message.reply_text(reply[:cut])
        reply = reply[cut:].lstrip("\n")
    if reply:
        await update.effective_message.reply_text(reply)


async def cmd_unknown(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(
        "Komanda nuk njihet. Komandat: /ndihme · /pastro — "
        "ose thjesht më shkruaj një mesazh. 💬")


async def on_non_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(
        "Për momentin kuptoj vetëm mesazhe me tekst. "
        "Shkruaj pyetjen tënde dhe të përgjigjem. 💬")


async def on_error(update, context):
    log.exception("gabim i pamenaxhuar", exc_info=context.error)
    try:
        if isinstance(update, Update) and update.effective_message:
            await update.effective_message.reply_text(
                "😕 Ndodhi një problem i përkohshëm. Provo përsëri pas pak.")
    except Exception:
        pass


def build_app():
    if not TOKEN:
        raise SystemExit("Mungon DERTLI_TG_TOKEN — vendose si variabël ambienti.")
    req = HTTPXRequest(connect_timeout=10.0, read_timeout=25.0,
                       write_timeout=25.0, pool_timeout=5.0,
                       httpx_kwargs=_HTTPX_KWARGS)
    app = Application.builder().token(TOKEN).request(req).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("ndihme", cmd_help))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("pastro", cmd_clear))
    # Vetëm biseda private: në grupe boti nuk konsumon kuotën globale
    # duke iu përgjigjur çdo mesazhi.
    app.add_handler(MessageHandler(
        filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE,
        on_message))
    app.add_handler(MessageHandler(
        filters.COMMAND & filters.ChatType.PRIVATE, cmd_unknown))
    app.add_handler(MessageHandler(
        ~filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE,
        on_non_text))
    app.add_error_handler(on_error)
    log.info("Dertli Bot (Telegram) u ndez.")
    return app


def main():
    # Përdorim i pavarur (zhvillim lokal): polling si më parë.
    # Në Botkeep përdoret serveri i vetëm webhook (supervisor.py).
    app = build_app()
    app.run_polling(bootstrap_retries=100, poll_interval=2.0)


if __name__ == "__main__":
    main()
