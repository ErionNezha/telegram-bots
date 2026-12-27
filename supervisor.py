# Created by Erion Nezha — © 2026 All rights reserved
"""Server i vetëm për botët Dertli + Support + EnClient në Botkeep (një proces).

Arkitektura (v2, 2026-10-13):
- NJË proces Python mban botët si Application-e PTB. (v1 kishte
  supervisor + nënprocese; memoria kalonte limitin 512MB → OOM loop.)
- @lexolibra_bot shërbehet nga shërbimi i vet lexolibra-bot (wbot.py).
- HTTP server (stdlib, threading) në $PORT:
  * GET  /         → health ("ok - telegram bots running")
  * POST /wh/<bot> → webhook i Telegram-it për atë bot (secret i detyrueshëm)
- Secili bot regjistron webhook-un e vet te Telegram në nisje; Telegram e
  zgjon vetë shërbimin kur vjen mesazh — pa keepalive, pa polling.
- Nëse WEBHOOK_SECRET mungon (zhvillim lokal), botët kalojnë në polling
  brenda të njëjtit proces.
- Postimi ditor i "librit të ditës" në kanalin @lexolibra (09:41, Tiranë)
  mbetet thread më vete si më parë (post_channel.py si nënproces i shkurtër).

NDRYSHIMI v3 (2026-10-31, rregullim kundër 503 "application is not
responding"):
- Serveri HTTP niset I PARI, para çdo pune me Telegram. Në v2 porta
  hapej VETËM pasi të dy botët regjistronin webhook-un (deri në 40
  riprova × 15s); nëse Telegram vonohej në nisje, Botkeep e shihte
  shërbimin si të vdekur dhe kthente 503.
- Regjistrimi i webhook-ut riprovohet PA FUND në background dhe NUK e
  vret më procesin (v2: pas 40 dështimeve ngrinte RuntimeError → procesi
  binte → ndërprerje derisa Botkeep ta rindezte).
- Çdo dështim nisjeje i një boti riprovohet pas 30s pa prekur botin tjetër.

NDRYSHIMI v3-merged (2026-11-05, AUDIT ULTRA-DEEP — K1/K3/H2/M1/M3):
- BASHKIMI me enclient: BOTS ka edhe "enclient" (CLIENT_BOT_TOKEN,
  kodi nga enclient-bot/deploy/botkeep-pkg/bots/enclient/). Pa këtë,
  deploy-i i v3-së do ta çaktivizonte @ErionNezhaBot (404 në /wh/enclient).
- K3: run_bot kap BaseException (modulet ngrenë SystemExit kur mungon
  token-i; except Exception nuk e kap) — përveç CancelledError që
  ri-ngrihet për mbyllje të pastër.
- H2: GET /health kthen JSON me gjendjen reale të READY (boti shënohet
  "ready" vetëm pas initialize + webhook/polling + start; 200 kur të 3
  botët janë gati, 503 kur ndonjë është poshtë). GET / mbetet 200
  gjithmonë (monitorët ekzistues varen nga ai). do_POST kthen 503
  derisa boti të jetë në READY, që Telegram-i ta riprovojë dërgimin.
- M3: do_POST ka cap 1 MB për Content-Length (413 mbi cap) + timeout
  leximi 15s (408 në timeout).
- M1: requirements.txt me versione të pin-uara + httpx i deklaruar.
"""
import asyncio
import hmac
import http.server
import importlib.util
import json
import os
import random
import socket
import ssl
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

from telegram import Update, User


def _load_dotenv():
    """Botkeep i ruan variablat në file-in .env (rrënja e projektit), jo në env të procesit.

    Ngarkohen me setdefault: env-i real (p.sh. Render) ka gjithmonë përparësi.
    """
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip().strip("\"'"))
    except OSError:
        pass


_load_dotenv()

# Alias-e për emrat e vjetër të variablave në panelin Botkeep
# (DERTLI_BOT_TOKEN / ENCLIENT_BOT_TOKEN nga migrimi i tetorit).
for _new, _old in (("DERTLI_TG_TOKEN", "DERTLI_BOT_TOKEN"),
                   ("CLIENT_BOT_TOKEN", "ENCLIENT_BOT_TOKEN")):
    if not os.environ.get(_new) and os.environ.get(_old):
        os.environ[_new] = os.environ[_old]

BASE = os.path.dirname(os.path.abspath(__file__))
SECRET = os.environ.get("WEBHOOK_SECRET", "").strip()
# AUDIT 2026-12-26: PA default Render. Më parë, nëse PUBLIC_BASE_URL
# mungonte, set_webhook e çonte webhook-un te shërbimi i vjetër Render
# (i fjetur) dhe botët heshtnin. Tani: pa BASE_URL nuk regjistrohet asgjë
# (webhook-u ekzistues mbetet), shënohet webhook_unverified te /health.
BASE_URL = (
    os.environ.get("PUBLIC_BASE_URL")
    or os.environ.get("RENDER_EXTERNAL_URL")
    or ""
).rstrip("/")
# GUARD DYFISHIMI (Render kthehet 2027-01-01): nëse ky kod nis në Render
# (RENDER=true vendoset nga platforma) dhe ALLOW_RENDER_BOTS != "1",
# botët NUK nisen dhe webhook-u NUK preket — instanca primare është
# Botkeep. Migrim i qëllimshëm në Render: ndal Botkeep-in + vendos
# ALLOW_RENDER_BOTS=1 + PUBLIC_BASE_URL e Render-it. KUJDES: guard-i
# mbron vetëm nëse ky version është deploy-uar edhe në Render, ose
# shërbimi Render çaktivizohet para 1 janarit; përndryshe kodi i vjetër
# atje mund ta vjedhë webhook-un (roja e webhook-ut këtu e kthen mbrapsht
# brenda ~10 min).
RENDER_BLOCKED = bool(os.environ.get("RENDER")) and \
    os.environ.get("ALLOW_RENDER_BOTS") != "1"
STARTED_AT = time.time()

# SHËNIM: @lexolibra_bot NUK shërbehet këtu — ai ka shërbimin e vet
# (lexolibra-bot, wbot.py) me webhook + veçoritë e plota (klubi i leximit).
# Dy shërbime mbi të njëjtin token luftojnë për webhook/getUpdates.
# "enclient" është @ErionNezhaBot (portali i klientëve) — token-i
# CLIENT_BOT_TOKEN; kodi + assets nga enclient-bot/deploy/botkeep-pkg/.
BOTS = [
    ("dertli", os.path.join(BASE, "bots", "dertli", "bot.py")),
    ("support", os.path.join(BASE, "bots", "support", "bot.py")),
    ("enclient", os.path.join(BASE, "bots", "enclient", "bot.py")),
]
ROUTES = {f"/wh/{name}": name for name, _ in BOTS}
APPS = {}
# H2: READY përmban vetëm botët që kanë përfunduar plotësisht nisjen
# (initialize + regjistrim webhook/polling + start). APPS vendoset PARA
# initialize() — një bot në dritaren e initialize() nuk është gati, dhe
# /health + do_POST duhet ta raportojnë si "down"/503, jo "ready"/200.
READY = set()
LOOP = None
# 2026-12-24: getMe varej nga Botkeep (TimedOut për të tre botët) megjithëse
# token-at dhe webhook-ët verifikoheshin OK nga jashtë. Identitetet e
# njohura (jo sekrete) lejojnë nisjen edhe kur getMe vonohet: boti merr
# update-e nga webhook-u dhe përgjigjet sapo egress-i kthehet. Një sondë
# në sfond e heq shenjën "outbound_degraded" kur getMe kalon sërish.
BOT_IDENTITY = {
    "dertli": (8850906372, "Dertli Bot", "dertlii_bot"),
    "support": (8924061158, "Lexo Libra Ndihmë", "lexolibra_help_bot"),
    "enclient": (8740543453, "ERIONXX Private Clients", "ErionNezhaBot"),
}
OUTBOUND_DEGRADED = set()
WEBHOOK_UNVERIFIED = set()  # webhook i paregjistruar/i paverifikuar
MODULES = {}  # modulet ngarkohen NJË herë (jo re-exec në çdo retry:
# enclient ka loop-e sfondi + store; re-exec-i i dyfishonte)
_WATCHDOG_TASKS = {}

# Postimi ditor i "librit të ditës" në kanalin @lexolibra (ora e Tiranës).
POST_SCRIPT = os.path.join(BASE, "bots", "lexolibra", "post_channel.py")
POST_STATE_FILE = os.path.join(BASE, ".channel_post_last")
POST_HOUR, POST_MINUTE = 9, 41

try:
    from zoneinfo import ZoneInfo
    _TIRANA = ZoneInfo("Europe/Tirane")
except Exception:
    _TIRANA = None


def _tirana_now():
    now_utc = datetime.now(timezone.utc)
    if _TIRANA is not None:
        try:
            return now_utc.astimezone(_TIRANA)
        except Exception:
            pass
    # fallback pa tzdata: rregulli EU DST (ora verore nga e diela e
    # fundit e marsit 01:00 UTC te e diela e fundit e tetorit 01:00 UTC)
    def _last_sunday(year, month):
        d = datetime(year, month, 28, 1, tzinfo=timezone.utc)
        while d.month == month:
            d += timedelta(days=1)
        d -= timedelta(days=1)
        return d - timedelta(days=(d.weekday() + 1) % 7)
    dst = _last_sunday(now_utc.year, 3) <= now_utc < _last_sunday(now_utc.year, 10)
    return now_utc + timedelta(hours=2 if dst else 1)


def _last_posted_date():
    try:
        with open(POST_STATE_FILE, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def _mark_posted(today):
    try:
        with open(POST_STATE_FILE, "w", encoding="utf-8") as f:
            f.write(today)
    except OSError as e:
        print(f"[channel-post] s'u ruajt gjendja: {e}", flush=True)


_POST_ATTEMPTS = {"day": "", "n": 0}


def channel_post_loop():
    """Planifikuesi i postimit ditor: një herë në ditë, pas orës 09:41 (Tiranë).

    Thread i lehtë (kontroll çdo 60s). Ekzekuton post_channel.py si nënproces,
    i cili trashëgon env vars e shërbimit (TELEGRAM_TOKEN). Nuk prek botët.
    """
    if RENDER_BLOCKED or os.environ.get("DISABLE_CHANNEL_POST") == "1":
        print("[channel-post] i çaktivizuar (guard dyfishimi / env)", flush=True)
        return
    print("[channel-post] planifikuesi i postimit ditor ndezur", flush=True)
    _done_day = ""  # postuar sot (edhe nëse shkrimi i state dështon:
    _warned_day = ""  # pa dublikatë në kanal; paralajmërim 1 herë/ditë)
    while True:
        try:
            now = _tirana_now()
            today = now.strftime("%Y-%m-%d")
            due = (now.hour, now.minute) >= (POST_HOUR, POST_MINUTE)
            if _POST_ATTEMPTS["day"] != today:
                _POST_ATTEMPTS.update({"day": today, "n": 0})
            if due and _last_posted_date() != today and _done_day != today \
                    and _POST_ATTEMPTS["n"] < 3:
                if not os.environ.get("TELEGRAM_TOKEN"):
                    if _warned_day != today:
                        _warned_day = today
                        print("[channel-post] kapërcehet: mungon "
                              "TELEGRAM_TOKEN", flush=True)
                else:
                    _POST_ATTEMPTS["n"] += 1
                    print(f"[channel-post] po postohet libri i ditës ({today})...",
                          flush=True)
                    r = subprocess.run([sys.executable, POST_SCRIPT],
                                       capture_output=True, text=True,
                                       timeout=180)
                    if r.returncode == 0:
                        _done_day = today
                        _mark_posted(today)
                        print("[channel-post] u postua me sukses", flush=True)
                    else:
                        tail = ((r.stderr or "") + (r.stdout or ""))[-300:]
                        print(f"[channel-post] DËSHTOI (kodi {r.returncode}): "
                              f"{tail}", flush=True)
        except Exception as e:
            print(f"[channel-post] gabim: {type(e).__name__}: {e}", flush=True)
        time.sleep(60)


def load_app(name, path):
    mod = MODULES.get(name)
    if mod is None:
        spec = importlib.util.spec_from_file_location(f"botmod_{name}", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        MODULES[name] = mod
    return mod.build_app()


MAX_BODY = 1_048_576  # M3: cap 1 MB për body-n e webhook-ut (Telegram dërgon < 64 KB)



# RADAR P2 bridge: pozicionet live per hartën në kohë reale
# (radar-p2-live.netlify.app). Vetëm pozicione autobusësh, me cache 10s;
# kredencialet ATD mbeten në env të këtij shërbimi dhe nuk dalin jashtë.
_P2_CACHE = {"ts": 0.0, "body": None, "fail_ts": 0.0}
_P2_MODULE = None
_P2_LOCK = threading.Lock()  # një lexim ATD në herë, edhe nën ngarkesë


def _p2_positions_body():
    # Lock: një lexim ATD në herë. Nëse një lexim është në vazhdim dhe ka
    # cache, kthe cache-in menjëherë — kërkesat publike nuk grumbullojnë
    # thread-e duke pritur (flood protection).
    if not _P2_LOCK.acquire(blocking=False):
        if _P2_CACHE["body"] is not None:
            return _P2_CACHE["body"]
        _P2_LOCK.acquire()
    try:
        return _p2_positions_body_locked()
    finally:
        _P2_LOCK.release()


def _p2_positions_body_locked():
    global _P2_MODULE
    now = time.time()
    # ts/fail_ts mund të jenë None (cache i papopulluar): pa guard,
    # now - None rrëzonte me TypeError në vend të "Pa sinjal".
    _ts = _P2_CACHE.get("ts") or 0.0
    _fail_ts = _P2_CACHE.get("fail_ts") or 0.0
    if _P2_CACHE["body"] is not None and now - _ts < 10:
        return _P2_CACHE["body"]
    # Cache negativ 60s: dështimi ATD (ose kredencialet që mungojnë) nuk
    # riprovohet në çdo kërkesë publike — pa këtë, çdo hit i hartës
    # bënte login te ATD (rrezik bllokimi llogarie + thread-e të varura).
    if _fail_ts and now - _fail_ts < 60:
        raise RuntimeError("atd_failed_cached")
    if _P2_MODULE is None:
        path = os.path.join(BASE, "bots", "enclient", "p2_bus.py")
        spec = importlib.util.spec_from_file_location("p2_bus_bridge", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _P2_MODULE = module
    vehicles = []
    try:
        fetched = _P2_MODULE.fetch_vehicles()
    except Exception:
        _P2_CACHE["fail_ts"] = time.time()
        raise
    for v in fetched:
        if not v.get("valid") or not _P2_MODULE._is_fresh(v):
            continue
        vehicles.append({
            "name": v.get("name"),
            "lat": v.get("lat"),
            "lng": v.get("lng"),
            "speed": v.get("speed"),
            "heading": v.get("heading"),
            "utc": v.get("utc"),
        })
    body = json.dumps({
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "vehicles": vehicles,
    }).encode("utf-8")
    # ts = koha e përfundimit, jo e fillimit (leximi i ngadaltë nuk e
    # bën cache-in të skadojë menjëherë).
    _P2_CACHE.update({"ts": time.time(), "body": body})
    return body


def _diag_telegram():
    """Sondë egress-i drejt api.telegram.org (pa token): DNS + TCP për
    çdo adresë (v4/v6 veç) + TLS/HTTPS. Vetëm me sekretin e webhook-ut."""
    out = {"host": "api.telegram.org"}
    t0 = time.time()
    try:
        infos = socket.getaddrinfo("api.telegram.org", 443, 0,
                                   socket.SOCK_STREAM)
    except Exception as e:
        out["dns_error"] = f"{type(e).__name__}: {e}"
        return out
    out["dns_s"] = round(time.time() - t0, 3)
    seen = []
    for fam, _typ, _proto, _canon, addr in infos[:6]:  # cap: jo varje e gjatë
        if addr in seen:
            continue
        seen.append(addr)
        entry = {"addr": addr[0], "family": "v6" if fam == socket.AF_INET6 else "v4"}
        t = time.time()
        try:
            with socket.create_connection(addr, timeout=8) as sock:
                entry["tcp_s"] = round(time.time() - t, 3)
                ctx = ssl.create_default_context()
                with ctx.wrap_socket(sock, server_hostname="api.telegram.org") as tls:
                    entry["tls"] = tls.version()
                    tls.sendall(b"GET / HTTP/1.1\r\nHost: api.telegram.org\r\nConnection: close\r\n\r\n")
                    entry["http"] = tls.recv(64).decode("latin1", "replace").splitlines()[0]
                    entry["https_s"] = round(time.time() - t, 3)
        except Exception as e:
            entry["error"] = f"{type(e).__name__}: {e}"
            entry["after_s"] = round(time.time() - t, 3)
        out.setdefault("addrs", []).append(entry)
    return out


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 30  # slowloris: lidhja e varur mbyllet pas 30s

    def _respond(self, code, body=b"", content_type="text/plain",
                 extra_headers=None):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/health":
            # H2: readiness real — vetëm botët në READY (nisje e plotë:
            # initialize + webhook/polling + start), jo thjesht në APPS.
            bots = {name: ("ready" if name in READY else "down")
                    for name, _ in BOTS}
            ok = all(v == "ready" for v in bots.values())
            degraded = bool(OUTBOUND_DEGRADED or WEBHOOK_UNVERIFIED
                            or RENDER_BLOCKED)
            body = json.dumps(
                {"status": "ok" if ok and not degraded else "degraded",
                 "bots": bots,
                 "outbound_degraded": sorted(OUTBOUND_DEGRADED),
                 "webhook_unverified": sorted(WEBHOOK_UNVERIFIED),
                 "render_blocked": RENDER_BLOCKED,
                 "uptime_s": round(time.time() - STARTED_AT),
                 "p2_positions_age_s": (
                     round(time.time() - _P2_CACHE["ts"])
                     if _P2_CACHE["body"] is not None
                     and isinstance(_P2_CACHE.get("ts"), (int, float))
                     else None)},
                sort_keys=True).encode("utf-8")
            self._respond(200 if ok else 503, body, "application/json")
            return
        if path == "/diag":
            if not SECRET or not hmac.compare_digest(
                    self.headers.get("X-Diag-Secret") or "", SECRET):
                self._respond(403)
                return
            body = json.dumps(_diag_telegram(), sort_keys=True).encode()
            self._respond(200, body, "application/json")
            return
        if path == "/api/p2/positions":
            try:
                body = _p2_positions_body()
            except Exception as exc:
                print(f"[radar-p2] positions failed: {exc}", flush=True)
                if _P2_CACHE["body"] is not None:
                    # Stale-on-error: harta mban pozicionet e fundit me
                    # shenjën stale + updated_at të vjetër, jo bosh.
                    stale = json.loads(_P2_CACHE["body"])
                    stale["stale"] = True
                    self._respond(200, json.dumps(stale).encode("utf-8"),
                                  "application/json",
                                  {"Access-Control-Allow-Origin": "*",
                                   "Cache-Control": "no-store"})
                    return
                body = json.dumps(
                    {"error": "atd_failed", "vehicles": []}).encode("utf-8")
                self._respond(502, body, "application/json",
                              {"Access-Control-Allow-Origin": "*"})
                return
            self._respond(200, body, "application/json",
                          {"Access-Control-Allow-Origin": "*",
                           "Cache-Control": "no-store"})
            return
        if path == "/":
            self._respond(200, b"ok - telegram bots running")
            return
        self._respond(404, b"not found")  # jo 200 për çdo rrugë: maskonte
        # linke të prishura dhe ngatërronte monitorët

    def do_HEAD(self):
        # monitorët me HEAD nuk marrin më 501
        path = self.path.split("?", 1)[0]
        code = 200 if path in ("/", "/health") else 404
        self.send_response(code)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):
        name = ROUTES.get(self.path.split("?", 1)[0])
        if name is None:
            self.close_connection = True  # body e palexuar — mos e
            self._respond(404)            # interpreto si request tjetër
            return
        if not SECRET or not hmac.compare_digest(
                self.headers.get("X-Telegram-Bot-Api-Secret-Token") or "",
                SECRET):
            self.close_connection = True
            self._respond(403)
            return
        # M3: cap-i kontrollohet PARA READY — edhe me botin poshtë,
        # një body >1 MB kthehet 413 pa u lexuar kurrë në memorie.
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length < 0:
            length = 0
        if length > MAX_BODY:
            self.close_connection = True
            self._respond(413)
            return
        app = APPS.get(name)
        if app is None or name not in READY or LOOP is None:
            # Boti s'ka përfunduar nisjen: Telegram-i riprovon dërgimin
            # (në vend që update-i të pranohej me 200 dhe të mbetej
            # i papërpunuar në queue-n e një app-i të pa-startuar).
            self.close_connection = True
            self._respond(503)
            return
        try:
            self.connection.settimeout(15)  # M3: timeout leximi
            raw = self.rfile.read(length) if length > 0 else b""
        except (OSError, ValueError):
            self._respond(408)
            return
        finally:
            try:
                self.connection.settimeout(None)
            except OSError:
                pass
        try:
            update = Update.de_json(json.loads(raw.decode("utf-8")), app.bot)
        except Exception:
            self._respond(400)
            return
        if update is None:
            self._respond(400)
            return
        asyncio.run_coroutine_threadsafe(app.update_queue.put(update), LOOP)
        self._respond(200)

    def log_message(self, *args):
        pass


async def register_webhook_forever(app, name):
    """Regjistrimi i webhook-ut riprovohet PA FUND dhe NUK e vret procesin.

    Në v2, pas 40 dështimeve ngrihej RuntimeError → procesi binte dhe
    shërbimi kthehej 503 derisa Botkeep ta rindezte. Tani: derisa të
    regjistrohet, boti thjesht nuk merr update-e; serveri HTTP përgjigjet
    normalisht gjatë gjithë kohës.
    """
    if not BASE_URL:
        WEBHOOK_UNVERIFIED.add(name)
        print(f"[server] '{name}': PUBLIC_BASE_URL mungon — webhook-u "
              f"ekzistues lihet siç është (nuk regjistrohet asgjë)",
              flush=True)
        return
    url = f"{BASE_URL}/wh/{name}"
    # 2026-12-24: mos e blloko nisjen pafundësisht te set_webhook. Webhook-u
    # është tashmë i regjistruar nga nisjet e mëparshme; dy prova, pastaj
    # kontroll getWebhookInfo, pastaj vazhdo (me sondë në sfond) — update-et
    # hyrëse nuk varen nga kjo thirrje dalëse.
    for attempt in (1, 2):
        try:
            await app.bot.set_webhook(
                url=url, secret_token=SECRET,
                allowed_updates=Update.ALL_TYPES)
            WEBHOOK_UNVERIFIED.discard(name)
            print(f"[server] webhook u regjistrua për '{name}': {url}",
                  flush=True)
            return
        except Exception as e:
            print(f"[server] set_webhook '{name}' dështoi "
                  f"(ripova {attempt}): {_cause_chain(e)}", flush=True)
            await asyncio.sleep(10)
    try:
        info = await app.bot.get_webhook_info()
        if info.url == url:
            WEBHOOK_UNVERIFIED.discard(name)
            print(f"[server] webhook '{name}' ishte tashmë korrekt; vazhdohet",
                  flush=True)
            return
        print(f"[server] webhook '{name}' është '{info.url}', pritej '{url}'",
              flush=True)
    except Exception as e:
        print(f"[server] getWebhookInfo '{name}' dështoi: {_cause_chain(e)}; "
              f"vazhdohet me webhook-un ekzistues", flush=True)
    # Nuk u verifikua: shënohet te /health dhe roja (watchdog) e riprovon
    # çdo 10 min derisa të regjistrohet — më parë boti mbetej "ready" pa
    # marrë kurrë update-e nëse webhook-u ishte i gabuar/mungonte.
    WEBHOOK_UNVERIFIED.add(name)


async def _webhook_watchdog(app, name):
    """Çdo 10 min: verifiko webhook-un; nëse një instancë tjetër e ka
    vjedhur (p.sh. Render i vjetër më 1 janar) ose s'është regjistruar,
    ktheje te BASE_URL. Suksesi provon edhe egress-in (heq degraded).
    Çaktivizohet me DISABLE_WEBHOOK_WATCHDOG=1 (migrim i qëllimshëm)."""
    if os.environ.get("DISABLE_WEBHOOK_WATCHDOG") == "1" or not BASE_URL:
        return
    url = f"{BASE_URL}/wh/{name}"
    while True:
        await asyncio.sleep(600)
        try:
            info = await app.bot.get_webhook_info()
            OUTBOUND_DEGRADED.discard(name)
            if info.url != url:
                print(f"[server] KUJDES: webhook '{name}' është "
                      f"'{info.url}', pritej '{url}' — po kthehet mbrapsht",
                      flush=True)
                await app.bot.set_webhook(
                    url=url, secret_token=SECRET,
                    allowed_updates=Update.ALL_TYPES)
                print(f"[server] webhook '{name}' u kthye te {url}",
                      flush=True)
            WEBHOOK_UNVERIFIED.discard(name)
        except Exception as e:
            WEBHOOK_UNVERIFIED.add(name)
            OUTBOUND_DEGRADED.add(name)
            print(f"[server] roja e webhook-ut '{name}' dështoi: "
                  f"{_cause_chain(e)}", flush=True)


def _cause_chain(e):
    parts = []
    seen = set()
    while e is not None and id(e) not in seen:
        seen.add(id(e))
        parts.append(f"{type(e).__name__}: {e}")
        e = e.__cause__ or e.__context__
    return " <- ".join(parts)


async def _outbound_probe(app, name):
    """Derisa getMe të kalojë sërish, boti shënohet outbound_degraded."""
    while name in OUTBOUND_DEGRADED:
        await asyncio.sleep(60)
        try:
            await app.bot.get_me()
            OUTBOUND_DEGRADED.discard(name)
            print(f"[server] egress-i u kthye për '{name}' (getMe OK)",
                  flush=True)
        except Exception as e:
            print(f"[server] sonda getMe '{name}' ende dështon: "
                  f"{_cause_chain(e)}", flush=True)


async def initialize_with_fallback(app, name):
    try:
        await asyncio.wait_for(app.initialize(), timeout=50)
        OUTBOUND_DEGRADED.discard(name)
        return
    except Exception as e:
        ident = BOT_IDENTITY.get(name)
        # Fallback për çdo dështim RRJETI (TimedOut/NetworkError/OSError),
        # JO për token të pavlefshëm (InvalidToken/Unauthorized/Forbidden
        # duhet të duken si gabim i vërtetë, jo "ready" i rremë).
        _net = type(e).__name__ in ("TimedOut", "NetworkError",
                                    "TimeoutError", "OSError",
                                    "ConnectionError") or \
            "timed out" in str(e).lower()
        if ident is None or not _net:
            raise
        print(f"[server] initialize '{name}' u vonua ({_cause_chain(e)}); "
              f"niset me identitetin e njohur, sonda në sfond", flush=True)
        bot_id, first_name, username = ident
        app.bot._bot_user = User(id=bot_id, first_name=first_name,
                                 is_bot=True, username=username)
        app.bot._bot_initialized = True
        OUTBOUND_DEGRADED.add(name)
        await app.initialize()  # bot.initialize kthehet menjëherë tani
        asyncio.create_task(_outbound_probe(app, name))


async def run_bot(name, path):
    """Nis një bot; çdo dështim riprovohet me backoff (10→60s + jitter)
    pa prekur botin tjetër dhe pa e vrarë procesin."""
    if RENDER_BLOCKED:
        print(f"[server] '{name}' NUK niset: guard dyfishimi Render "
              f"(ALLOW_RENDER_BOTS != 1). Primari është Botkeep.",
              flush=True)
        while True:
            await asyncio.sleep(3600)
    delay = 10
    while True:
        try:
            app = load_app(name, path)
            APPS[name] = app
            await initialize_with_fallback(app, name)
            if SECRET:
                await register_webhook_forever(app, name)
            elif os.environ.get("ALLOW_POLLING") == "1":
                await app.updater.start_polling(poll_interval=2.0)
                print(f"[server] '{name}' në polling (ALLOW_POLLING=1)",
                      flush=True)
            else:
                # Pa sekret nuk kalohet në polling në heshtje: polling-u
                # lufton me webhook-un ekzistues dhe mund ta fshijë.
                raise RuntimeError(
                    "WEBHOOK_SECRET mungon dhe ALLOW_POLLING != 1")
            await app.start()
            # post_init (loop-et e sfondit të enclient) nis VETËM pas
            # start-it të suksesshëm, jo në build_app.
            _mod = MODULES.get(name)
            if _mod is not None and hasattr(_mod, "post_init"):
                await _mod.post_init(app)
            _old_wd = _WATCHDOG_TASKS.get(name)
            if _old_wd is not None and not _old_wd.done():
                _old_wd.cancel()
            if SECRET:
                _WATCHDOG_TASKS[name] = asyncio.create_task(
                    _webhook_watchdog(app, name))
            READY.add(name)
            delay = 10
            print(f"[server] boti '{name}' gati", flush=True)
            # Monitor: nëse app-i ndalon pas nisjes, health nuk duhet të
            # thotë "ready" përgjithmonë — hiqe nga READY dhe rinis.
            while getattr(app, "running", True):
                await asyncio.sleep(30)
            print(f"[server] boti '{name}' ndaloi pas nisjes; riniset",
                  flush=True)
            READY.discard(name)
            APPS.pop(name, None)
            try:
                await app.shutdown()
            except Exception:
                pass
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            APPS.pop(name, None)
            READY.discard(name)
            raise
        except BaseException as e:
            # Pastro app-in e dështuar (klientët httpx) që retry-t të mos
            # grumbullojnë lidhje; enclient përjashtohet — loop-et e tij
            # të sfondit përdorin bot-in e app-it të parë.
            try:
                if name != "enclient" and 'app' in locals():
                    await asyncio.wait_for(app.shutdown(), timeout=10)
            except Exception:
                pass
            # K3: modulet ngrenë SystemExit kur mungon token-i
            # (dertli bot.py:229, support bot.py:227, enclient bot.py:4310);
            # except Exception nuk e kap SystemExit-in → task-i vdiste
            # heshturazi dhe HTTP mbetej 200. Tani riprovohet pas 30s.
            APPS.pop(name, None)
            READY.discard(name)
            wait = delay + random.uniform(0, 5)
            print(f"[server] boti '{name}' dështoi në nisje: "
                  f"{_cause_chain(e)} (riprovohet pas {wait:.0f}s)",
                  flush=True)
            await asyncio.sleep(wait)
            delay = min(delay * 2, 60)


async def amain():
    global LOOP
    LOOP = asyncio.get_running_loop()
    # v3: serveri HTTP niset I PARI, para çdo pune me Telegram. Kështu porta
    # e caktuar (SERVER_PORT) përgjigjet menjëherë, edhe nëse regjistrimi
    # i webhook-ut vonohet ose dështon — Botkeep nuk e sheh më shërbimin
    # si "not responding".
    if SECRET and len(SECRET) < 16:
        print("[server] KUJDES: WEBHOOK_SECRET është i shkurtër (<16) — "
              "zëvendësoje me një sekret të gjatë të rastësishëm",
              flush=True)
    if RENDER_BLOCKED:
        print("[server] GUARD DYFISHIMI AKTIV: instancë Render pa "
              "ALLOW_RENDER_BOTS=1 — botët nuk nisen, webhook-u nuk preket",
              flush=True)
    port = int(os.environ.get("PORT") or os.environ.get("SERVER_PORT") or "10000")

    class _Server(http.server.ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True

    srv = _Server(("0.0.0.0", port), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    print(f"[server] HTTP server në portin {port}", flush=True)
    for i, (name, path) in enumerate(BOTS):
        async def _staggered(name=name, path=path, i=i):
            await asyncio.sleep(i * 7)  # jo tre getMe njëkohësisht
            await run_bot(name, path)
        asyncio.create_task(_staggered())
    await asyncio.Event().wait()


def main():
    threading.Thread(target=channel_post_loop, daemon=True,
                     name="channel-post").start()
    asyncio.run(amain())


if __name__ == "__main__":
    main()
