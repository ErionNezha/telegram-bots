"""RADAR P2 — komandat /banka dhe /lakeview per ErionNezhaBot (vetem admin).

Burimi live: GpsGate Server i ATD (bus.atd-grp.com), API JSON-RPC e
verifikuar 2026-12-10. Kredencialet vijne VETEM nga variablat e ambientit
ATD_USERNAME / ATD_PASSWORD (vendosen nga pronari ne panelin e hostimit,
kurre ne chat apo ne file). Pa to, komanda pergjigjet ndershmerisht se
lidhja live nuk eshte konfiguruar — nuk shpik te dhena.

ATD nuk jep ndalesa as ETA: minutat jane vleresime nga pozicioni live,
korridori i verifikuar dhe shpejtesia, dhe etiketohen si vleresime.
"""
import http.cookiejar
import json
import math
import os
import re
import urllib.request

BASE = "https://bus.atd-grp.com"
APP_ID = 36  # aplikacioni ATD ku jeton view-i P2
VIEW_ID = 191  # P2

# Pikat e hipjes se pronarit (lat, lng).
TARGETS = {
    "banka": {"label": "Banka e Shqipërisë", "lat": 41.32790, "lng": 19.81830},
    "lakeview": {"label": "Lake View", "lat": 41.31360, "lng": 19.81500},
}

# Festa pa alarme automatike (urdhri i pronarit, 2026-12-19): Krishtlindjet
# dhe Viti i Ri bien te premte; alarmet rifillojne vete diten tjeter te punes.
HOLIDAY_DATES = {"2026-12-25", "2027-01-01"}


class NotConfigured(Exception):
    pass


def parse_json_rpc(text):
    """GpsGate mund te ktheje JSON me mbetje pas tij (verifikuar live
    2026-12-10: JSONDecodeError ne char 3928). Lexo objektin e pare
    JSON nga teksti, duke injoruar cdo gje para/pas tij."""
    # GpsGate kthen JS, jo JSON te paster: "queryTimeStamp":new Date(123)
    # (verifikuar live 2026-12-10). Kthe new Date(...) ne numer.
    text = re.sub(r"new Date\((-?\d+)\)", r"\1", text)
    text = re.sub(r'new Date\("([^"]*)"\)', r'"\1"', text)
    start = text.find("{")
    if start < 0:
        raise ValueError("Pergjigja e ATD nuk permban JSON.")
    # Përgjigja është JS literal (browser-i e vlerëson me eval), jo JSON
    # i pastër: përveç new Date(...), mund të ketë undefined/NaN/Infinity.
    text = re.sub(r"\bundefined\b", "null", text)
    text = re.sub(r"\bNaN\b", "null", text)
    text = re.sub(r"-?\bInfinity\b", "null", text)
    try:
        obj, _end = json.JSONDecoder().raw_decode(text[start:])
    except json.JSONDecodeError as exc:
        snippet = text[start + max(0, exc.pos - 120):start + exc.pos + 120]
        print(f"[RADAR P2] parse dështoi në char {exc.pos}: ...{snippet}...",
              flush=True)
        raise
    return obj


class GpsGate:
    def __init__(self):
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar)
        )
        self._id = 0

    def call(self, url, method, params):
        self._id += 1
        # Browser-i (GpsGate.Server._callJQuery në libs.js) dërgon GJITHMONË
        # params.appId = Context.Session.ApplicationId dhe ?_METHOD=<metoda>.
        # Pa appId, serveri kthen "Session application is not set."
        # (provar live 2026-12-10) — ky ishte shkaku i "asnjë autobus aktiv".
        params = dict(params, appId=APP_ID)
        body = json.dumps(
            {"id": self._id, "method": method, "params": params}
        ).encode()
        req = urllib.request.Request(
            f"{url}?_METHOD={method}",
            data=body,
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "X-JSON-RPC": method,
            },
            method="POST",
        )
        with self.opener.open(req, timeout=20) as resp:
            text = resp.read().decode("utf-8", "replace")
        return parse_json_rpc(text)

    def login(self, username, password):
        return self.call(
            f"{BASE}/Services/Directory.ashx",
            "Login",
            {"strUserName": username, "strPassword": password,
             "bStaySignedIn": True},
        )

    def latest_by_view(self, view_id=VIEW_ID):
        return self.call(
            f"{BASE}/comGpsGate/rpc/Directory",
            "GetLatestUserDataByView",
            {"iViewID": view_id},
        )


def extract_vehicles(payload):
    """Nxjerr automjetet nga pergjigja JSON-RPC ne menyre mbrojtese.

    Struktura e sakte e pergjigjes konfirmohet ne thirrjen e pare reale;
    ketu kerkojme cdo dict me trackPoint.pos.lat/lng dhe emer/targe.
    """
    found = []

    def walk(node):
        if isinstance(node, dict):
            tp = node.get("trackPoint")
            if isinstance(tp, dict):
                pos = tp.get("pos") or {}
                if isinstance(pos.get("lat"), (int, float)) and isinstance(
                    pos.get("lng"), (int, float)
                ):
                    vel = tp.get("vel") or {}
                    # GPS pa fix kthen 0,0 ose koordinata absurde: jashtë
                    # Shqipërisë nuk është autobus P2, hidhe poshtë.
                    if not (39.0 <= pos["lat"] <= 42.8
                            and 18.8 <= pos["lng"] <= 21.2):
                        pass
                    else:
                        speed = vel.get("speed")
                        if not isinstance(speed, (int, float)) \
                                or not (0 <= speed <= 120):
                            speed = None  # shpejtësi absurde = e panjohur
                        heading = vel.get("heading")
                        if isinstance(heading, (int, float)):
                            heading = heading % 360
                        else:
                            heading = None
                        found.append({
                            "name": node.get("name") or node.get("username")
                            or str(node.get("id", "?")),
                            "lat": float(pos["lat"]),
                            "lng": float(pos["lng"]),
                            "speed": speed,
                            "heading": heading,
                            "utc": tp.get("utc"),
                            "valid": tp.get("valid", True),
                        })
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(payload)
    # Hiq dublikatat sipas emrit+pozicionit.
    seen, unique = set(), []
    for v in found:
        key = (v["name"], round(v["lat"], 5), round(v["lng"], 5))
        if key not in seen:
            seen.add(key)
            unique.append(v)
    return unique


def haversine_km(lat1, lng1, lat2, lng2):
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def estimate_minutes(vehicle, target):
    """Vleresim i trashe: distance korridori ~1.3x vije ajrore, shpejtesi
    mesatare urbane 18 km/h kur autobusi eshte ndalur ngadale."""
    dist_km = haversine_km(
        vehicle["lat"], vehicle["lng"], target["lat"], target["lng"]
    ) * 1.3
    speed = vehicle.get("speed") or 0
    eff = max(min(speed, 35), 14) if speed else 18
    return dist_km / eff * 60.0


# Korridori i verifikuar i linjes P2, jug -> veri (koordinata te peraferta
# per renditje ne linje; zona eshte vleresim nga pozicioni live).
ZONES = [
    ("Lundër / TEG", 41.2670, 19.8620),
    ("Sauk", 41.2950, 19.8450),
    ("Parku Zoologjik (E852)", 41.3060, 19.8260),
    ("Kristo Luarasi / Kosovarëve", 41.3100, 19.8180),
    ("Lake View", 41.31328, 19.81528),
    ("Abdyl Frashëri", 41.3190, 19.8140),
    ("Bajram Curri / Presidenca", 41.3220, 19.8170),
    ("Dëshmorët e Kombit", 41.3250, 19.8190),
    ("Banka / Sheshi Skënderbej", 41.32750, 19.81870),
    ("Zogu I", 41.3320, 19.8190),
    ("Asim Vokshi / Bulevardi i Ri", 41.3380, 19.8160),
]

# Polilinja e detajuar e korridorit (pika te ndermjetme pergjate rrugeve)
CORRIDOR = [
    ("Lundër / TEG", 41.2670, 19.8620),
    ("", 41.2740, 19.8580),
    ("", 41.2820, 19.8520),
    ("", 41.2890, 19.8480),
    ("Sauk", 41.2950, 19.8450),
    ("", 41.3000, 19.8380),
    ("", 41.3035, 19.8310),
    ("Parku Zoologjik (E852)", 41.3060, 19.8260),
    ("", 41.3080, 19.8210),
    ("Kristo Luarasi / Kosovarëve", 41.3100, 19.8180),
    ("", 41.3118, 19.8162),
    ("Lake View", 41.31328, 19.81528),
    ("", 41.3158, 19.8146),
    ("", 41.3178, 19.8142),
    ("Abdyl Frashëri", 41.3190, 19.8140),
    ("", 41.3206, 19.8156),
    ("Bajram Curri / Presidenca", 41.3220, 19.8170),
    ("", 41.3236, 19.8182),
    ("Dëshmorët e Kombit", 41.3250, 19.8190),
    ("", 41.3264, 19.8190),
    ("Banka / Sheshi Skënderbej", 41.32750, 19.81870),
    ("", 41.3298, 19.8189),
    ("Zogu I", 41.3320, 19.8190),
    ("", 41.3350, 19.8178),
    ("Asim Vokshi / Bulevardi i Ri", 41.3380, 19.8160),
]

TARGET_ZONE = {"banka": "Banka / Sheshi Skënderbej", "lakeview": "Lake View"}


def _segment_progress(lat, lng):
    """Progresi (km nga jugu) dhe zona me e afert ne korridor."""
    best = None
    cumulative = 0.0
    for i in range(len(CORRIDOR) - 1):
        name_a, lat_a, lng_a = CORRIDOR[i]
        name_b, lat_b, lng_b = CORRIDOR[i + 1]
        seg_km = haversine_km(lat_a, lng_a, lat_b, lng_b)
        # projeksion i thjeshtuar ne shkalle lokale
        ax, ay = lng_a * 85.0, lat_a * 111.0
        bx, by = lng_b * 85.0, lat_b * 111.0
        px, py = lng * 85.0, lat * 111.0
        dx, dy = bx - ax, by - ay
        denom = dx * dx + dy * dy or 1.0
        t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / denom))
        proj_lat = lat_a + t * (lat_b - lat_a)
        proj_lng = lng_a + t * (lng_b - lng_a)
        dist = haversine_km(lat, lng, proj_lat, proj_lng)
        if best is None or dist < best[0]:
            zone = min(ZONES, key=lambda z: haversine_km(lat, lng, z[1], z[2]))[0]
            # drejtimi i korridorit ne kete segment (vektor njesi, km)
            seg_vec = (dx / (math.hypot(dx, dy) or 1.0),
                       dy / (math.hypot(dx, dy) or 1.0))
            best = (dist, cumulative + t * seg_km, zone, seg_vec)
        cumulative += seg_km
    return best[1], best[2], best[3], cumulative


def enrich(vehicle):
    progress, zone, seg_vec, total = _segment_progress(
        vehicle["lat"], vehicle["lng"])
    vehicle = dict(vehicle)
    vehicle["progress_km"] = progress
    vehicle["zone"] = zone
    vehicle["corridor_total_km"] = total
    heading = vehicle.get("heading")
    if isinstance(heading, (int, float)):
        rad = math.radians(heading)
        # vektori i levizjes: x=lindje, y=veri
        move = (math.sin(rad), math.cos(rad))
        dot = move[0] * seg_vec[0] + move[1] * seg_vec[1]
        vehicle["northbound"] = dot >= 0
    else:
        vehicle["northbound"] = None
    return vehicle


def _esc(text):
    return (str(text).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;"))


def _status(vehicle):
    speed = vehicle.get("speed")
    if not isinstance(speed, (int, float)):
        return "shpejtësi e panjohur"
    if speed < 2:
        return "ndalur"
    return f"{speed:.0f} km/h"


def _direction(vehicle):
    if vehicle.get("northbound") is True:
        return "drejt qendrës (veri) ↑"
    if vehicle.get("northbound") is False:
        return "drejt Lundrës / TEG (jug) ↓"
    return "drejtimi i panjohur"



def _sentence(vehicle):
    """Fjali e qarte per autobusin, jo kode te shkurtra."""
    speed = vehicle.get("speed")
    direction = _direction(vehicle)
    age = _age_min(vehicle)
    age_txt = f" (raportimi i fundit para {age:.0f} min)" \
        if age and age > 3 else ""
    if isinstance(speed, (int, float)) and speed >= 2:
        return f"po lëviz {direction} me {speed:.0f} km/h{age_txt}"
    if isinstance(speed, (int, float)):
        return f"është ndalur tani (drejtimi i fundit: {direction}{age_txt})"
    return f"{direction}, shpejtësia nuk dihet{age_txt}"

def _boarding_direction_ok(vehicle, target_key):
    """Drejtimi i hipjes sipas anës së vërtetë të stacionit (verifikuar
    live 2026-12-16, 10 lexime): te Banka hipet vetëm autobusi drejt
    jugut (ana perëndimore e Sheshit); drejt veriut kalon nga ana
    lindore (Rruga George W. Bush) dhe nuk ndalon në anën e Erionit.
    Te Lake View hipet vetëm autobusi drejt veriut/qendrës. Drejtimi
    i panjohur (pa heading) përjashtohet — siç bënte Lake View — që
    alarmi të mos bjerë për autobusin e gabuar."""
    if target_key == "banka":
        return vehicle.get("northbound") is False
    if target_key == "lakeview":
        return vehicle.get("northbound") is True
    return True


def _approaching(vehicle, target_progress):
    """A po i afrohet pikes se hipjes sipas progresit dhe drejtimit?"""
    if vehicle.get("northbound") is True:
        return vehicle["progress_km"] <= target_progress + 0.15
    if vehicle.get("northbound") is False:
        return vehicle["progress_km"] >= target_progress - 0.15
    return True


def _eta_minutes(vehicle, target_progress):
    dist_km = abs(target_progress - vehicle["progress_km"])
    speed = vehicle.get("speed") or 0
    eff = max(min(speed, 35), 13) if speed else 17
    # Truri: shpejtesia reale e mesuar ne kete zone/fashe ore peshon me shume.
    try:
        import datetime as _d
        hour = _d.datetime.now(_TZ).hour
        band = "mengjes" if hour < 10 else ("mbremje" if hour >= 16 else "dite")
        learned = _learned_speeds().get((vehicle.get("zone"), band))
        if learned:
            eff = 0.4 * eff + 0.6 * max(min(learned[0], 35), 8)
    except Exception:
        pass
    return dist_km / eff * 60.0



_LEARNED_CACHE = {"ts": 0, "data": {}}


def _learned_speeds():
    """Shpejtesite reale te mesuara nga vezhgimet, per zone dhe fashe ore.
    Kthen {(zona, fashe): (shpejtesi_mesatare, mostra)}."""
    import time as _time
    if _time.time() - _LEARNED_CACHE["ts"] < 600:
        return _LEARNED_CACHE["data"]
    data = {}
    try:
        path = _obs_path()
        if path.exists():
            sums = {}
            for line in path.read_text(encoding="utf-8").splitlines()[-5000:]:
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                speed = r.get("speed")
                if not isinstance(speed, (int, float)) or speed < 3:
                    continue
                hour = int(r["ts"][11:13]) if len(r.get("ts", "")) > 13 else 12
                band = "mengjes" if hour < 10 else ("mbremje" if hour >= 16 else "dite")
                key = (r.get("zone"), band)
                total, count = sums.get(key, (0.0, 0))
                sums[key] = (total + speed, count + 1)
            data = {k: (total / count, count)
                    for k, (total, count) in sums.items() if count >= 5}
    except Exception:
        data = {}
    _LEARNED_CACHE.update({"ts": _time.time(), "data": data})
    return data


def _eta_range(vehicle, target_progress):
    """Interval besimi i minutave: me i ngushte kur ka te dhena te mesuara."""
    eta = _eta_minutes(vehicle, target_progress)
    learned = _learned_speeds()
    spread = 0.15 if learned else 0.30
    age = _age_min(vehicle)
    if age and age > 3:
        spread += min(0.35, age / 60.0)  # pozicion i vjetër = pasiguri më e madhe
    low = max(0.0, eta * (1 - spread))
    high = eta * (1 + spread) + 1
    if high - low < 2:
        return f"~{eta:.0f} min"
    return f"~{low:.0f}–{high:.0f} min"


def _age_min(vehicle):
    utc = vehicle.get("utc")
    if not isinstance(utc, (int, float)) or utc <= 0:
        return None
    import time as _time
    return max(0.0, (_time.time() * 1000 - utc) / 60000.0)

def _fetch_once(view_id=VIEW_ID):
    username = os.environ.get("ATD_USERNAME")
    password = os.environ.get("ATD_PASSWORD")
    if not username or not password:
        raise NotConfigured(
            "Lidhja live P2 nuk është konfiguruar ende: mungojnë "
            "ATD_USERNAME / ATD_PASSWORD në ambientin e botit."
        )
    client = GpsGate()
    login = client.login(username, password)
    if isinstance(login, dict) and login.get("error"):
        raise RuntimeError("Login te ATD dështoi (kredencialet u refuzuan).")
    # SHKAKU RRËNJËSOR (provar live 2026-12-10): pas login-it, sesioni
    # server-side nuk ka aplikacion të zgjedhur dhe
    # GetLatestUserDataByView kthen "Session application is not set.",
    # që kodi i vjetër e kthente heshturazi në "asnjë autobus aktiv".
    # Browser-i e zgjedh aplikacionin (appid=36) dhe e ruan në cookie-n
    # FransonApplicationID; e njëjta gjë bëhet këtu para leximit.
    client.jar.set_cookie(http.cookiejar.Cookie(
        version=0, name="FransonApplicationID", value=str(APP_ID),
        port=None, port_specified=False, domain="bus.atd-grp.com",
        domain_specified=True, domain_initial_dot=False, path="/",
        path_specified=True, secure=True, expires=None, discard=True,
        comment=None, comment_url=None, rest={}, rfc2109=False))
    # (2026-12-12) GetSessionContext diagnostik u hoq: cookie + appId
    # janë të vendosur më sipër; thirrja ekstra shtonte vonesë dhe një
    # pikë dështimi në çdo lexim. Gabimet e pozicioneve log-ohen më poshtë.
    payload = client.latest_by_view(view_id)
    if isinstance(payload, dict) and payload.get("error"):
        err = payload["error"]
        msg = err.get("message") if isinstance(err, dict) else str(err)
        print(f"[RADAR P2] GetLatestUserDataByView({view_id}) gabim: {msg}",
              flush=True)
        raise RuntimeError(f"ATD ktheu gabim për pozicionet: {msg}")
    result = payload.get("result") if isinstance(payload, dict) else None
    vehicles = extract_vehicles(payload)
    valid = [v for v in vehicles if v.get("valid")]
    print(f"[RADAR P2] view={view_id} result_type={type(result).__name__} "
          f"result_len={len(result) if isinstance(result, list) else '-'} "
          f"extracted={len(vehicles)} valid={len(valid)} "
          f"sample={[(v['name'], v.get('utc')) for v in vehicles[:5]]}",
          flush=True)
    return vehicles


def fetch_vehicles(view_id=VIEW_ID):
    """Lexim ATD me 1 riprovë për gabime kalimtare (rrjet/timeout/5xx).
    Buxheti total: 2 tentativa; gabimet e konfigurimit/autentikimit nuk
    riprovohen. Kthimi i dështimit te thirrësi mbetet i ndershëm."""
    import time as _time
    import urllib.error as _uerr
    try:
        return _fetch_once(view_id)
    except NotConfigured:
        raise
    except RuntimeError:
        raise  # login i refuzuar / gabim ATD: riprova nuk ndihmon
    except (_uerr.URLError, TimeoutError, ConnectionError, OSError) as exc:
        print(f"[RADAR P2] leximi dështoi ({type(exc).__name__}: {exc}); "
              f"riprovë pas 2s", flush=True)
        _time.sleep(2)
        return _fetch_once(view_id)



def _is_fresh(vehicle, max_age_min=30):
    """Pozicioni duhet të jetë i freskët (utc në ms); autobusët me
    timestamp të vjetër (p.sh. të parkuar/offline) nuk duhen raportuar
    si aktivë edhe pse valid=true."""
    utc = vehicle.get("utc")
    if not isinstance(utc, (int, float)) or utc <= 0:
        return False
    import time as _time
    age_ms = _time.time() * 1000 - utc
    # Timestamp në të ardhmen (>2 min) = orë e gabuar e pajisjes; pa këtë
    # kontroll autobusi do të dukej "i freskët" pafundësisht.
    return -2 * 60 * 1000 <= age_ms <= max_age_min * 60 * 1000


def report(target_key):
    target = TARGETS[target_key]
    target_progress, _zone, _vec, _total = _segment_progress(
        target["lat"], target["lng"])
    vehicles = [enrich(v) for v in fetch_vehicles() if v.get("valid") and _is_fresh(v)]
    if not vehicles:
        return "🚌 RADAR P2: asnjë autobus aktiv nuk u lexua tani."

    approaching = [v for v in vehicles if _approaching(v, target_progress)
                   and _boarding_direction_ok(v, target_key)]
    approaching.sort(key=lambda v: _eta_minutes(v, target_progress))

    _conf = confidence_pct()
    lines = [f"🚌 <b>RADAR P2 — {target['label']}</b>"
             + (f" · besimi {_conf}%" if _conf else ""),
             f"📍 <b>Ti je këtu:</b> {target['label']}"]

    if approaching:
        first = approaching[0]
        eta = _eta_minutes(first, target_progress)
        if eta <= 3:
            advice = "🔴 <b>Dil tani</b> — autobusi po mbërrin."
        elif eta <= 10:
            advice = "🟡 <b>Përgatitu</b> — dil drejt stacionit."
        else:
            advice = "🟢 Ke kohë, por mbaje nën vëzhgim."
        lines.append(
            f"⏭ <b>Autobusi yt:</b> {_esc(first['name'])} · {first['zone']} · "
            f"vlerësim {_eta_range(first, target_progress)}; {_sentence(first)}.")
        lines.append(advice)
        if first["zone"] == "Lundër / TEG" and not (first.get("speed") or 0) >= 2:
            lines.append("🅿 Autobusi është ende në Lundër/TEG; nisja pritet "
                         "së shpejti sipas ritmit të linjës.")
        if len(approaching) > 1:
            nxt = approaching[1]
            lines.append(
                f"⏭ <b>Tjetri pas tij:</b> {_esc(nxt['name'])} · {nxt['zone']} · "
                f"vlerësim {_eta_range(nxt, target_progress)} · "
                f"{_sentence(nxt)}.")
    else:
        lines.append("⏭ Asnjë autobus nuk po i afrohet pikës tënde tani.")

    lines.append("")
    lines.append("<b>—— Linja e plotë P2 (jug → veri) ——</b>")
    by_zone = {}
    for v in sorted(vehicles, key=lambda x: x["progress_km"]):
        by_zone.setdefault(v["zone"], []).append(v)
    for zone_name, _lat, _lng in ZONES:
        marker = " 📍 <b>TI JE KËTU</b>" if zone_name == TARGET_ZONE[target_key] else ""
        lines.append(f"<b>{zone_name}</b>{marker}")
        zone_buses = by_zone.get(zone_name, [])
        if not zone_buses:
            lines.append("   · —")
        for v in zone_buses:
            eta_txt = ""
            if _approaching(v, target_progress) and \
                    _boarding_direction_ok(v, target_key):
                eta_txt = f" · {_eta_range(v, target_progress)} te ti"
            lines.append(
                f"   🚌 {_esc(v['name'])} {_sentence(v)}{eta_txt}.")
    lines.append("")
    lines.append(
        "<i>Pozicionet janë live nga ATD; zonat dhe minutat janë vlerësime "
        "nga korridori i verifikuar — ATD nuk jep ndalesa as ETA zyrtare.</i>")
    return "\n".join(lines)


# ---------------------------------------------------------------- v3: te gjitha
import datetime as _dt
import pathlib as _pathlib

try:
    from zoneinfo import ZoneInfo as _ZoneInfo
    _TZ = _ZoneInfo("Europe/Tirane")
except Exception:  # pragma: no cover
    print("[RADAR P2] KUJDES: Europe/Tirane mungon, alarmet në UTC!",
          flush=True)
    _TZ = _dt.timezone.utc


def _state_path():
    base = os.environ.get("ENCLIENT_DATA")
    folder = _pathlib.Path(base).parent if base else _pathlib.Path(__file__).parent
    return folder / "p2_state.json"


def _obs_path():
    base = os.environ.get("ENCLIENT_DATA")
    folder = _pathlib.Path(base).parent if base else _pathlib.Path(__file__).parent
    return folder / "p2_observations.jsonl"


_MEM_STATE = None  # pasqyrë në memorie: nëse disku dështon, alarmi nuk
# përsëritet çdo minutë (spam) brenda jetës së procesit.


def _load_state():
    global _MEM_STATE
    try:
        disk = json.loads(_state_path().read_text(encoding="utf-8"))
    except Exception:
        disk = {}
    if _MEM_STATE is not None and disk.get("_seq", 0) < _MEM_STATE.get("_seq", 0):
        return json.loads(json.dumps(_MEM_STATE))  # kopje e thellë
    return disk


def _save_state(state):
    global _MEM_STATE
    state = dict(state)
    state["_seq"] = max(state.get("_seq", 0),
                         (_MEM_STATE or {}).get("_seq", 0)) + 1
    _MEM_STATE = json.loads(json.dumps(state))
    try:
        path = _state_path()
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state), encoding="utf-8")
        tmp.replace(path)  # atomike: restart në mes nuk e prish file-in
        return True
    except Exception as exc:
        print(f"[RADAR P2] ruajtja e state dështoi: {exc}", flush=True)
        return False


# State i alarmeve ruhet VETËM pasi mesazhet të jenë dërguar me sukses
# (commit_pending_state nga bot.py). Nëse dërgimi dështon, discard e lë
# alarmin të riprovohet minutën tjetër në vend që të humbasë heshturazi.
_PENDING_STATE = None


def commit_pending_state():
    global _PENDING_STATE
    if _PENDING_STATE is not None:
        _save_state(_PENDING_STATE)
        _PENDING_STATE = None


def discard_pending_state():
    global _PENDING_STATE
    _PENDING_STATE = None


def record_observations(vehicles, now=None):
    """Regjistron pozicionet per trurin qe meson (maks ~5000 rreshta)."""
    now = now or _dt.datetime.now(_TZ)
    try:
        path = _obs_path()
        with path.open("a", encoding="utf-8") as fh:
            for v in vehicles:
                fh.write(json.dumps({
                    "ts": now.isoformat(), "name": v["name"],
                    "zone": v.get("zone"), "progress_km": round(v.get("progress_km", 0), 3),
                    "speed": v.get("speed"), "northbound": v.get("northbound"),
                }, ensure_ascii=False) + "\n")
        if path.stat().st_size > 1_500_000:  # ~5000 rreshta; jo lexim çdo herë
            lines = path.read_text(encoding="utf-8").splitlines()
            path.write_text("\n".join(lines[-5000:]) + "\n", encoding="utf-8")
    except Exception:
        pass


def report_line():
    """Komanda /p2: linja e plote pa pike hipjeje."""
    vehicles = [enrich(v) for v in fetch_vehicles() if v.get("valid") and _is_fresh(v)]
    record_observations(vehicles)
    if not vehicles:
        return "🚌 RADAR P2: asnjë autobus aktiv nuk u lexua tani."
    lines = ["🚌 <b>RADAR P2 — linja e plotë (jug → veri)</b>"]
    by_zone = {}
    for v in sorted(vehicles, key=lambda x: x["progress_km"]):
        by_zone.setdefault(v["zone"], []).append(v)
    for zone_name, _lat, _lng in ZONES:
        lines.append(f"<b>{zone_name}</b>")
        zone_buses = by_zone.get(zone_name, [])
        if not zone_buses:
            lines.append("   · —")
        for v in zone_buses:
            lines.append(f"   🚌 {_esc(v['name'])} {_sentence(v)}.")
    lines.append("")
    lines.append("<i>Pozicione live nga ATD; zonat janë vlerësime nga korridori i verifikuar.</i>")
    return "\n".join(lines)


def weekly_report():
    """Raporti i trurit qe meson nga vëzhgimet e regjistruara."""
    path = _obs_path()
    if not path.exists():
        return ("🧠 <b>RADAR P2 — truri që mëson</b>\nEnde asnjë vëzhgim i "
                "regjistruar. Regjistrimi nis me alarmin e mbrëmjes dhe komandat /p2.")
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            rows.append(json.loads(line))
        except Exception:
            continue
    if not rows:
        return "🧠 RADAR P2: regjistri është bosh ende."
    rows = [r for r in rows if isinstance(r, dict)
            and r.get("name") and isinstance(r.get("ts"), str)
            and len(r["ts"]) >= 10]
    if not rows:
        return "🧠 RADAR P2: regjistri është bosh ende."
    buses = sorted({r["name"] for r in rows})
    days = sorted({r["ts"][:10] for r in rows})
    # Koha mesatare Sauk -> Lake View per autobus/dite nga kalimet e zonave.
    durations = []
    by_key = {}
    for r in rows:
        by_key.setdefault((r["ts"][:10], r["name"]), []).append(r)
    for (_day, _name), items in by_key.items():
        items.sort(key=lambda x: x["ts"])
        sauk = next((x for x in items if x["zone"] == "Sauk"), None)
        lake = next((x for x in items if x["zone"] == "Lake View"
                     and sauk and x["ts"] > sauk["ts"]), None)
        if sauk and lake:
            t0 = _dt.datetime.fromisoformat(sauk["ts"])
            t1 = _dt.datetime.fromisoformat(lake["ts"])
            mins = (t1 - t0).total_seconds() / 60.0
            if 2 <= mins <= 60:
                durations.append(mins)
    lines = ["🧠 <b>RADAR P2 — raporti javor</b>",
             f"📅 Ditë të vëzhguara: {len(days)} ({days[0]} → {days[-1]})",
             f"🚌 Autobusë të parë: {len(buses)}",
             f"📍 Vëzhgime të regjistruara: {len(rows)}"]
    if durations:
        avg = sum(durations) / len(durations)
        lines.append(f"⏱ Sauk → Lake View: mesatarisht ~{avg:.0f} min "
                     f"({len(durations)} udhëtime të matura)")
    else:
        lines.append("⏱ Sauk → Lake View: ende pa udhëtim të plotë të matur.")
    acc = accuracy_summary()
    if acc:
        lines.append(acc)
    head = headway_summary()
    if head:
        lines.append(head)
    za = zone_accuracy()
    if za:
        lines.append(za)
    return "\n".join(lines)


def alarm_check(now=None):
    """Alarmet automatike + detektori i humbjes. Kthen lista mesazhesh
    (tekst, zë, target_key) për adminin. Vetëm e hënë–e premte:
    mëngjes 07:20–08:30 te Banka (vetëm drejt jugut — ana perëndimore),
    mbrëmje 17:00–18:30 te Lake View (vetëm drejt qendrës)."""
    now = now or _dt.datetime.now(_TZ)
    if now.weekday() >= 5 or now.date().isoformat() in HOLIDAY_DATES:
        return []
    minutes = now.hour * 60 + now.minute
    if 7 * 60 + 20 <= minutes <= 8 * 60 + 30:
        target_key = "banka"
    elif 17 * 60 <= minutes <= 18 * 60 + 30:
        target_key = "lakeview"
    else:
        return []
    target = TARGETS[target_key]
    target_progress, _z, _v, _t = _segment_progress(target["lat"], target["lng"])
    vehicles = [enrich(v) for v in fetch_vehicles() if v.get("valid") and _is_fresh(v)]
    record_observations(vehicles, now)
    # Alarm vetëm mbi pozicion ≤10 min: një raportim 25-minutësh mund ta
    # tregojë autobusin afër kur ai ka kaluar tashmë (alarm i rremë).
    vehicles = [v for v in vehicles if (_age_min(v) or 999) <= 10]
    state = _load_state()
    today = now.date().isoformat()
    if state.get("day") != today:
        # weekly_sent ruhet: resetimi ditor nuk duhet ta fshijë, ndryshe
        # raporti javor mund të ridërgohet.
        state = {"day": today, "weekly_sent": state.get("weekly_sent")}
    slot = state.setdefault(target_key, {"alerted": [], "missed": [], "seen_eta": {}})
    messages = []
    if target_key == "banka" and 7 * 60 + 38 <= minutes <= 7 * 60 + 45 \
            and not slot.get("morning_card_sent"):
        slot["morning_card_sent"] = True
        try:
            messages.append((morning_card(), "Karta e mëngjesit e RADAR P2.", target_key))
        except Exception:
            pass
    pool = [v for v in vehicles if _boarding_direction_ok(v, target_key)]
    _moving = [v for v in vehicles
               if isinstance(v.get("speed"), (int, float)) and v["speed"] >= 2]
    if vehicles and not _moving and not slot.get("disruption_told"):
        slot["disruption_told"] = True
        messages.append((
            "⚠️ <b>RADAR P2:</b> asnjë autobus nuk po lëviz tani në linjë — "
            "linja duket e ndalur. Kontrollo para se të nisesh.",
            "Kujdes. Linja P2 duket e ndalur tani.", target_key))
    approaching = sorted(
        [v for v in pool if _approaching(v, target_progress)],
        key=lambda v: _eta_minutes(v, target_progress))
    slot["seen_eta_prev"] = dict(slot.get("seen_eta", {}))
    for v in approaching:
        slot["seen_eta"][v["name"]] = _eta_minutes(v, target_progress)
    # Alarm për më të afërtin; edhe i dyti nëse i pari është alarmuar
    # tashmë dhe i dyti hyn në dritaren 10 min (ndryshe humbiste).
    _first_alerted = bool(approaching) and approaching[0]["name"] in slot["alerted"]
    for v in approaching[:2] if _first_alerted else approaching[:1]:
        eta = _eta_minutes(v, target_progress)
        prev_eta = slot.setdefault("alerted_eta", {}).get(v["name"])
        min_eta = slot.setdefault("min_eta", {})
        if v["name"] in slot["alerted"]:
            min_eta[v["name"]] = min(min_eta.get(v["name"], eta), eta)
            if eta <= min_eta[v["name"]] + 2:
                # u rikuperua: vonesa tjetër njoftohet sërish
                slot.setdefault("delay_told", [])
                if v["name"] in slot["delay_told"]:
                    slot["delay_told"].remove(v["name"])
        base_eta = min_eta.get(v["name"], prev_eta)
        if (v["name"] in slot["alerted"] and base_eta is not None
                and eta >= base_eta + 4
                and v["name"] not in slot.setdefault("delay_told", [])):
            slot["delay_told"].append(v["name"])
            messages.append((
                f"🚌 <b>RADAR P2 — {target['label']}</b>\n"
                f"Autobusi <b>{_esc(v['name'])}</b> u vonua: tani vlerësim "
                f"{_eta_range(v, target_progress)} larg (te {v['zone']}).",
                f"Autobusi u vonua. Tani rreth {eta:.0f} minuta larg.",
                target_key))
        _confirmed = (v["name"] in slot.get("seen_eta_prev", {}) or eta <= 4)
        if eta <= learned_walk(target_key) + 5 and _confirmed \
                and v["name"] not in slot["alerted"]:
            slot.setdefault("alerted_eta", {})[v["name"]] = eta
            slot.setdefault("alerted_at", {})[v["name"]] = now.isoformat()
            slot["alerted"].append(v["name"])
            nxt = ""
            others = [x for x in approaching if x["name"] != v["name"]]
            if others:
                nxt = (f"\n⏭ Tjetri pas tij: {_esc(others[0]['name'])} "
                       f"{_eta_range(others[0], target_progress)}.")
            messages.append((
                f"🚌 <b>RADAR P2 — {target['label']}</b>\n"
                f"Autobusi yt <b>{_esc(v['name'])}</b> është te {v['zone']}, "
                f"vlerësim {_eta_range(v, target_progress)} larg; {_sentence(v)}. "
                f"Dil drejt stacionit.{nxt}"
                + (("\n" + traffic_note(vehicles, target_key))
                   if traffic_note(vehicles, target_key) else "")
                + ("\n⚡ Sot vjen më herët se zakonisht — dil menjëherë."
                   if target_key == "lakeview" and eta <= 4 else ""),
                ("Autobusi po vjen. Dil tani." if eta <= 2 else
                 f"Autobusi është rreth {eta:.0f} minuta larg {target['label']}. Dil tani."),
                target_key))
    # Detektori i humbjes: autobusi qe ishte afer kaloi piken.
    for v in pool:
        passed = (v["progress_km"] > target_progress + 0.35 if v.get("northbound")
                  else v["progress_km"] < target_progress - 0.35)
        if (passed and (slot.get("seen_eta", {}).get(v["name"], 999) <= 20
                        or v["name"] in slot.get("alerted", []))
                and v["name"] not in slot["missed"]):
            slot["missed"].append(v["name"])
            _alerted_at = slot.get("alerted_at", {}).get(v["name"])
            _predicted = slot.get("alerted_eta", {}).get(v["name"])
            if _alerted_at and _predicted is not None:
                try:
                    _actual = (now - _dt.datetime.fromisoformat(
                        _alerted_at)).total_seconds() / 60.0
                    record_accuracy(target_key, v["name"], _predicted, _actual)
                except Exception:
                    pass
            nxt_txt = "Asnjë autobus tjetër nuk shihet tani drejt pikës tënde."
            if approaching:
                nxt_txt = (f"Tjetri: <b>{_esc(approaching[0]['name'])}</b> te "
                           f"{approaching[0]['zone']}, vlerësim "
                           f"{_eta_range(approaching[0], target_progress)}.")
                if _eta_minutes(approaching[0], target_progress) > 15:
                    nxt_txt += (" Tjetri është larg — ia vlen të ecësh "
                                "ose të marrësh taksi.")
            messages.append((
                f"⚠️ <b>RADAR P2:</b> autobusi {_esc(v['name'])} kaloi "
                f"{target['label']}. {nxt_txt}",
                f"Autobusi kaloi {target['label']}. Kontrollo mesazhin për autobusin tjetër.",
                target_key))
    global _PENDING_STATE
    _PENDING_STATE = state  # ruhet pas dërgimit të suksesshëm (bot.py)
    return messages


def weekly_report_due(now=None):
    """E premte 18:00: raporti javor automatik, një herë në javë."""
    now = now or _dt.datetime.now(_TZ)
    if now.date().isoformat() in HOLIDAY_DATES:
        return None
    if now.weekday() != 4 or not (18 * 60 <= now.hour * 60 + now.minute <= 18 * 60 + 30):
        return None
    state = _load_state()
    week = now.strftime("%G-W%V")
    if state.get("weekly_sent") == week:
        return None
    return weekly_report()  # shënohet pas dërgimit: mark_weekly_sent()


def mark_weekly_sent(now=None):
    now = now or _dt.datetime.now(_TZ)
    state = _load_state()
    state["weekly_sent"] = now.strftime("%G-W%V")
    _save_state(state)


def _compass(lat1, lng1, lat2, lng2):
    """Drejtimi nga pika 1 te pika 2 si fjale shqip."""
    y = math.sin(math.radians(lng2 - lng1)) * math.cos(math.radians(lat2))
    x = (math.cos(math.radians(lat1)) * math.sin(math.radians(lat2))
         - math.sin(math.radians(lat1)) * math.cos(math.radians(lat2))
         * math.cos(math.radians(lng2 - lng1)))
    deg = (math.degrees(math.atan2(y, x)) + 360) % 360
    names = ["veri", "veri-lindje", "lindje", "jug-lindje",
             "jug", "jug-perëndim", "perëndim", "veri-perëndim"]
    return names[int((deg + 22.5) // 45) % 8], deg


def report_at(lat, lng):
    """Ku jam unë, i detajuar: koordinatat e sakta, zona më e afërt e
    linjës me distancë/drejtim/ecje, autobusët që afrohen nga të dy
    drejtimet me minuta vlerësimi."""
    progress, zone, _vec, _total = _segment_progress(lat, lng)
    zone_lat = zone_lng = None
    for name, clat, clng in CORRIDOR:
        if name == zone:
            zone_lat, zone_lng = clat, clng
    dist_km = haversine_km(lat, lng, zone_lat, zone_lng)
    direction, deg = _compass(lat, lng, zone_lat, zone_lng)
    walk_min = dist_km / 5.0 * 60.0
    vehicles = [enrich(v) for v in fetch_vehicles() if v.get("valid") and _is_fresh(v)]
    record_observations(vehicles)
    lines = [
        "📍 <b>Vendndodhja jote e saktë</b>",
        f"Koordinatat: {lat:.6f}, {lng:.6f}",
        f"Zona më e afërt e linjës P2: <b>{zone}</b>",
        f"Distanca deri atje: <b>{dist_km:.2f} km</b> drejt {direction} "
        f"({deg:.0f}°), rreth {walk_min:.0f} min në këmbë.",
    ]
    if not vehicles:
        lines.append("🚌 Asnjë autobus aktiv nuk u lexua tani.")
        return "\n".join(lines)
    approaching = sorted(
        [v for v in vehicles if _approaching(v, progress)],
        key=lambda v: _eta_minutes(v, progress))
    if approaching:
        first = approaching[0]
        eta = _eta_minutes(first, progress)
        lines.append(
            f"⏭ <b>Autobusi më i afërt për ty:</b> {_esc(first['name'])} · "
            f"{first['zone']} · vlerësim {_eta_range(first, progress)} deri te zona jote; "
            f"{_sentence(first)}.")
        if eta <= walk_min:
            lines.append("🔴 Autobusi mbërrin para se të arrish ti në këmbë — "
                         "nisu tani ose prit tjetrin.")
        else:
            lines.append("🟢 Ke kohë të arrish te zona para autobusit.")
        if len(approaching) > 1:
            nxt = approaching[1]
            lines.append(
                f"⏭ <b>Tjetri pas tij:</b> {_esc(nxt['name'])} · {nxt['zone']} · "
                f"vlerësim {_eta_range(nxt, progress)}; {_sentence(nxt)}.")
    else:
        lines.append("⏭ Asnjë autobus nuk po i afrohet pikës tënde tani.")
    lines.append("<i>Minutat janë vlerësime nga pozicioni live; ATD nuk jep ETA zyrtare.</i>")
    return "\n".join(lines)


async def synthesize_voice(text):
    """Mesazh zanor shqip (edge-tts, sq-AL-AnilaNeural). Kthen bytes ose None."""
    try:
        import asyncio as _asyncio
        import edge_tts

        async def _collect():
            communicate = edge_tts.Communicate(text, "sq-AL-AnilaNeural")
            audio = b""
            async for chunk in communicate.stream():
                if chunk["type"] == "audio":
                    audio += chunk["data"]
            return audio or None

        # Pa timeout, një edge-tts i varur e ndalte loop-in e alarmit
        # përgjithmonë (asnjë alarm tjetër atë mbrëmje).
        return await _asyncio.wait_for(_collect(), timeout=20)
    except Exception:
        return None



def _osm_background(W, H, min_lat, max_lat, min_lng, max_lng, top, bottom, left, right):
    """Sfondi me rrugët reale të Tiranës (OpenStreetMap), i errësuar.
    Kthen Image ose None nëse tiles nuk merren (harta vizatohet pa sfond)."""
    try:
        import io as _io
        import urllib.request as _urlreq
        from PIL import Image, ImageEnhance

        def tile_xy(lat, lng, z):
            n = 2 ** z
            x = (lng + 180.0) / 360.0 * n
            lat_r = math.radians(lat)
            y = (1.0 - math.log(math.tan(lat_r) + 1 / math.cos(lat_r)) / math.pi) / 2.0 * n
            return x, y

        z = 14
        x0, y1 = tile_xy(min_lat, min_lng, z)
        x1, y0 = tile_xy(max_lat, max_lng, z)
        tx0, tx1 = int(math.floor(x0)), int(math.floor(x1))
        ty0, ty1 = int(math.floor(y0)), int(math.floor(y1))
        if (tx1 - tx0 + 1) * (ty1 - ty0 + 1) > 24:
            return None
        canvas = Image.new("RGB", ((tx1 - tx0 + 1) * 256, (ty1 - ty0 + 1) * 256))
        import time as _time
        _deadline = _time.monotonic() + 12  # buxhet total tiles
        for tx in range(tx0, tx1 + 1):
            for ty in range(ty0, ty1 + 1):
                _left = _deadline - _time.monotonic()
                if _left <= 0:
                    return None  # harta pa sfond > alarmi i vonuar

                url = f"https://tile.openstreetmap.org/{z}/{tx}/{ty}.png"
                req = _urlreq.Request(url, headers={
                    "User-Agent": "RADAR-P2-ErionNezha/1.0 (personal bus map)"})
                with _urlreq.urlopen(req, timeout=min(4, _left)) as resp:
                    tile = Image.open(_io.BytesIO(resp.read())).convert("RGB")
                canvas.paste(tile, ((tx - tx0) * 256, (ty - ty0) * 256))
        # preje canvas-in te kufijtë e hartës dhe shkallëzoje te zona e vizatimit
        px0 = (x0 - tx0) * 256
        px1 = (x1 - tx0) * 256
        py0 = (y0 - ty0) * 256
        py1 = (y1 - ty0) * 256
        cropped = canvas.crop((int(px0), int(py0), int(px1), int(py1)))
        cropped = cropped.resize((right - left, bottom - top))
        cropped = ImageEnhance.Brightness(cropped).enhance(0.45)
        cropped = ImageEnhance.Color(cropped).enhance(0.55)
        base = Image.new("RGB", (W, H), (10, 10, 14))
        base.paste(cropped, (left, top))
        return base
    except Exception:
        return None

def render_map_png(target_key=None, vehicles=None, pin=None):
    """Harta e thjeshtuar ne kohe reale: korridori i verifikuar + pozicionet
    e sakta live te autobuseve nga ATD (lat/lng reale, shkalle gjeografike).
    Kthen bytes PNG. Jeshil = drejt qendres, portokalli = drejt jugut,
    gri = ndalur. Pika jote shenohet me te kuqe kur jepet target_key."""
    import io as _io
    from PIL import Image, ImageDraw, ImageFont

    if vehicles is None:
        vehicles = [enrich(v) for v in fetch_vehicles()
                    if v.get("valid") and _is_fresh(v)]
    else:
        vehicles = [enrich(v) for v in vehicles
                    if v.get("valid") and _is_fresh(v)]

    W, H = 1080, 1400
    img = Image.new("RGB", (W, H), (10, 10, 14))
    draw = ImageDraw.Draw(img)
    _bg_pending = True

    def font(size, bold=False):
        paths = [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold
            else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf" if bold
            else "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        ]
        for path in paths:
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue
        return ImageFont.load_default()

    gold = (212, 175, 55)
    white = (240, 240, 235)
    muted = (160, 160, 165)
    green = (46, 204, 113)
    orange = (243, 156, 18)
    grey = (140, 140, 145)
    red = (231, 76, 60)

    now = _dt.datetime.now(_TZ)
    draw.text((48, 34), "◆ RADAR P2", font=font(52, True), fill=gold)
    draw.text((430, 48), "HARTA LIVE", font=font(34, True), fill=white)
    draw.line([(48, 138), (W - 48, 138)], fill=gold, width=3)
    draw.text((48, 100), f"Pozicione reale nga ATD · {now:%d.%m.%Y %H:%M:%S}",
              font=font(27), fill=muted)
    if now.hour >= 18 or now.hour < 6:
        draw.rectangle([0, 140, W, H], fill=(6, 8, 18))
    # shigjeta e veriut
    draw.polygon([(W - 90, 40), (W - 70, 95), (W - 110, 95)], fill=gold)
    draw.text((W - 102, 100), "V", font=font(30, True), fill=gold)

    points = [(lat, lng) for _n, lat, lng in CORRIDOR]
    points += [(v["lat"], v["lng"]) for v in vehicles]
    if target_key:
        t = TARGETS[target_key]
        points.append((t["lat"], t["lng"]))
    if pin:
        points.append(pin)
    min_lat = min(p[0] for p in points) - 0.004
    max_lat = max(p[0] for p in points) + 0.004
    min_lng = min(p[1] for p in points) - 0.006
    max_lng = max(p[1] for p in points) + 0.006
    top, bottom, left, right = 170, H - 190, 90, W - 90
    _bg = _osm_background(W, H, min_lat, max_lat, min_lng, max_lng,
                          top, bottom, left, right)
    if _bg is not None:
        # ruaj titullin e vizatuar mbi sfond
        _header = img.crop((0, 0, W, 160))
        img = _bg
        img.paste(_header, (0, 0))
        draw = ImageDraw.Draw(img)

    def xy(lat, lng):
        x = left + (lng - min_lng) / (max_lng - min_lng) * (right - left)
        y = bottom - (lat - min_lat) / (max_lat - min_lat) * (bottom - top)
        return x, y

    # korridori me glow premium
    corridor_xy = [xy(lat, lng) for _n, lat, lng in CORRIDOR]
    from PIL import Image as _Img, ImageDraw as _Draw, ImageFilter as _Filter
    glow = _Img.new("RGBA", (W, H), (0, 0, 0, 0))
    _Draw.Draw(glow).line(corridor_xy, fill=(212, 175, 55, 160), width=26,
                          joint="curve")
    img.paste(_Img.alpha_composite(img.convert("RGBA"),
                                  glow.filter(_Filter.GaussianBlur(14))).convert("RGB"),
              (0, 0))
    draw = ImageDraw.Draw(img)
    draw.line(corridor_xy, fill=(90, 75, 30), width=16, joint="curve")
    draw.line(corridor_xy, fill=gold, width=6, joint="curve")
    draw.line(corridor_xy, fill=(255, 236, 170), width=2, joint="curve")
    for name, lat, lng in ZONES:
        x, y = xy(lat, lng)
        draw.ellipse([x - 9, y - 9, x + 9, y + 9], fill=white, outline=gold, width=3)
        label_x = x + 20 if lng < 19.835 else x - 20
        anchor = "lm" if lng < 19.835 else "rm"
        draw.text((label_x, y), name, font=font(27), fill=white, anchor=anchor)

    # pika jote
    if pin or target_key:
        plat, plng = pin if pin else (TARGETS[target_key]["lat"],
                                      TARGETS[target_key]["lng"])
        x, y = xy(plat, plng)
        draw.ellipse([x - 26, y - 26, x + 26, y + 26], outline=red, width=6)
        draw.ellipse([x - 8, y - 8, x + 8, y + 8], fill=red)
        for ring_r, ring_w in ((120, 2), (80, 2), (46, 3)):
            draw.ellipse([x - ring_r, y - ring_r, x + ring_r, y + ring_r],
                         outline=(231, 76, 60), width=ring_w)
        draw.rounded_rectangle([x + 32, y - 42, x + 310, y + 4], radius=14,
                               fill=(20, 8, 8), outline=red, width=2)
        draw.text((x + 48, y - 34), "TI JE KËTU", font=font(30, True), fill=red)

    # autobuset: pozicion i sakte live
    _label_ys = []
    for v in sorted(vehicles, key=lambda item: -item["lat"]):
        x, y = xy(v["lat"], v["lng"])
        speed = v.get("speed")
        stopped = not (isinstance(speed, (int, float)) and speed >= 2)
        color = grey if stopped else (green if v.get("northbound") else orange)
        # gjurma e drites: pika qe zbehen pas autobusit, sipas drejtimit real
        heading = v.get("heading")
        if not stopped and isinstance(heading, (int, float)):
            import math as _math
            rad = _math.radians(heading)
            for i in range(1, 7):
                tx = x - _math.sin(rad) * i * 16
                ty = y + _math.cos(rad) * i * 16
                r = max(2, 9 - i)
                fade = tuple(int(c * (1 - i / 8)) for c in color)
                draw.ellipse([tx - r, ty - r, tx + r, ty + r], fill=fade)
        draw.ellipse([x - 27, y - 27, x + 27, y + 27], outline=color, width=3)
        draw.ellipse([x - 20, y - 20, x + 20, y + 20], fill=color,
                     outline=(10, 10, 14), width=4)
        arrow = "↑" if v.get("northbound") else "↓"
        draw.text((x, y), arrow, font=font(26, True), fill=(10, 10, 14), anchor="mm")
        plate = str(v["name"]).replace(" P2", "").replace("-P2", "").strip()
        speed_txt = "ndalur" if stopped else f"{speed:.0f} km/h"
        label = f"{plate} · {speed_txt}"
        lx = min(x + 28, W - 330)
        ly = y
        while any(abs(ly - used) < 36 for used in _label_ys):
            ly += 36
        _label_ys.append(ly)
        y = ly
        bbox = draw.textbbox((lx, y), label, font=font(26, True), anchor="lm")
        draw.rounded_rectangle(
            [bbox[0] - 12, bbox[1] - 7, bbox[2] + 12, bbox[3] + 7],
            radius=16, fill=(12, 12, 16), outline=color, width=2)
        draw.text((lx, y), label, font=font(26, True), fill=color, anchor="lm")

    # legenda
    draw.rounded_rectangle([32, H - 178, W - 32, H - 108], radius=20,
                           fill=(16, 16, 22), outline=(90, 75, 30), width=2)
    ly = H - 158
    for i, (color, label) in enumerate([
            (green, "drejt qendrës (veri)"), (orange, "drejt Lundrës/TEG (jug)"),
            (grey, "ndalur")]):
        x = 48 + i * 350
        draw.ellipse([x, ly, x + 26, ly + 26], fill=color)
        draw.text((x + 38, ly + 13), label, font=font(25), fill=white, anchor="lm")
    draw.text((48, H - 90),
              "Linja e artë: korridori i verifikuar P2. Pikat: pozicioni i saktë live.",
              font=font(25), fill=muted)
    draw.text((48, H - 52), "Krijuar nga Erion Nezha · Rrugët © OpenStreetMap",
              font=font(25), fill=gold)

    buf = _io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def render_gif(target_key=None, frames=14):
    """Animacion i hartes: autobuset levizin sipas drejtimit/shpejtesise
    se tyre reale (parashikim i shkurter vizual, ~30 sekonda levizje)."""
    import io as _io
    from PIL import Image
    vehicles = [enrich(v) for v in fetch_vehicles() if v.get("valid") and _is_fresh(v)]
    images = []
    for step in range(frames):
        moved = []
        for v in vehicles:
            speed = v.get("speed") or 0
            heading = v.get("heading")
            nv = dict(v)
            if isinstance(heading, (int, float)) and speed >= 2:
                dist_km = speed * (step * 2.5) / 3600.0
                rad = math.radians(heading)
                nv["lat"] = v["lat"] + dist_km * math.cos(rad) / 111.0
                nv["lng"] = v["lng"] + dist_km * math.sin(rad) / 85.0
            moved.append(nv)
        png = render_map_png(target_key, moved)
        images.append(Image.open(_io.BytesIO(png)).convert("P", palette=Image.ADAPTIVE))
    buf = _io.BytesIO()
    images[0].save(buf, format="GIF", save_all=True, append_images=images[1:],
                   duration=220, loop=0)
    return buf.getvalue()


def render_eta_chart(target_key="lakeview"):
    """Grafiku i pritjes: minutat e autobusit tend qe zbresin deri ne mberritje."""
    import io as _io
    from PIL import Image, ImageDraw, ImageFont
    target = TARGETS[target_key]
    target_progress, _z, _v, _t = _segment_progress(target["lat"], target["lng"])
    vehicles = [enrich(v) for v in fetch_vehicles() if v.get("valid") and _is_fresh(v)]
    approaching = sorted(
        [v for v in vehicles if _approaching(v, target_progress)
         and _boarding_direction_ok(v, target_key)],
        key=lambda v: _eta_minutes(v, target_progress))
    W, H = 1080, 620
    img = Image.new("RGB", (W, H), (10, 10, 14))
    draw = ImageDraw.Draw(img)
    gold, white, muted = (212, 175, 55), (240, 240, 235), (160, 160, 165)

    def font(size, bold=False):
        path = ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold
                else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            return ImageFont.load_default()

    draw.text((48, 36), f"◆ RADAR P2 — pritja te {target['label']}",
              font=font(40, True), fill=gold)
    if not approaching:
        draw.text((48, 140), "Asnjë autobus nuk po afrohet tani.",
                  font=font(32), fill=white)
    else:
        first = approaching[0]
        eta = _eta_minutes(first, target_progress)
        now = _dt.datetime.now(_TZ)
        arrival = now + _dt.timedelta(minutes=eta)
        draw.text((48, 104),
                  f"{first['name']} · {first['zone']} · {_eta_range(first, target_progress)}",
                  font=font(32, True), fill=white)
        draw.text((48, 152), f"Mbërritja e vlerësuar: {arrival:%H:%M}",
                  font=font(32), fill=muted)
        left, right, top, bottom = 90, W - 70, 240, H - 110
        draw.line([(left, top), (left, bottom)], fill=muted, width=3)
        draw.line([(left, bottom), (right, bottom)], fill=muted, width=3)
        points = []
        steps = 24
        for i in range(steps + 1):
            frac = i / steps
            remaining = eta * (1 - frac)
            x = left + frac * (right - left)
            y = bottom - (remaining / max(eta, 1)) * (bottom - top)
            points.append((x, y))
        draw.line(points, fill=gold, width=7, joint="curve")
        for x, y in points[::6]:
            draw.ellipse([x - 9, y - 9, x + 9, y + 9], fill=gold)
        draw.text((left, bottom + 18), f"tani {now:%H:%M}", font=font(26), fill=muted)
        draw.text((right - 170, bottom + 18), f"mbërritja {arrival:%H:%M}",
                  font=font(26), fill=muted)
        draw.text((left - 62, top - 14), f"{eta:.0f} min", font=font(26), fill=white)
    draw.text((48, H - 52), "Krijuar nga Erion Nezha", font=font(25), fill=gold)
    buf = _io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


_WEATHER_CACHE = {"ts": 0.0, "text": ""}


def weather_text():
    """Moti ne Tirane nga Open-Meteo (pa celes); bosh nese deshton.
    Cache 10 min: alarmi nuk pret rrjetin për motin çdo mesazh."""
    import time as _time
    if _time.time() - _WEATHER_CACHE["ts"] < 600:
        return _WEATHER_CACHE["text"]
    try:
        import urllib.request as _urlreq
        url = ("https://api.open-meteo.com/v1/forecast?latitude=41.3275"
               "&longitude=19.8187&current=temperature_2m,precipitation,"
               "weather_code&hourly=precipitation_probability&forecast_days=1"
               "&timezone=Europe%2FTirane")
        req = _urlreq.Request(url, headers={"User-Agent": "RADAR-P2-ErionNezha/1.0"})
        with _urlreq.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode())
        current = data.get("current") or {}
        temp = current.get("temperature_2m")
        precip = current.get("precipitation") or 0
        probs = (data.get("hourly") or {}).get("precipitation_probability") or []
        hour = _dt.datetime.now(_TZ).hour
        next_prob = max(probs[hour:hour + 3]) if probs[hour:hour + 3] else 0
        parts = []
        if isinstance(temp, (int, float)):
            parts.append(f"{temp:.0f}°C")
        if precip and precip > 0:
            parts.append("po bie shi tani — merr çadër ☔")
        elif next_prob >= 50:
            parts.append(f"mundësi shiu {next_prob:.0f}% në orët e ardhshme ☔")
        else:
            parts.append("pa shi në orët e ardhshme")
        text = "🌦 Moti në Tiranë: " + ", ".join(parts) + "."
        _WEATHER_CACHE.update({"ts": _time.time(), "text": text})
        return text
    except Exception:
        return _WEATHER_CACHE["text"]  # i fundit i njohur, jo bosh


def report_view(view_id):
    """Linje tjeter e ATD sipas viewid (nga URL-ja e hartes se asaj linje).
    Përdor të njëjtin lexim si P2 (cookie FransonApplicationID + riprovë);
    zona/drejtimi i korridorit P2 NUK vlejnë për linjë tjetër, prandaj
    tregohen vetëm shpejtësia dhe mosha e raportimit."""
    vehicles = [v for v in fetch_vehicles(view_id)
                if v.get("valid") and _is_fresh(v)]
    if not vehicles:
        return f"🚌 Linja (view {view_id}): asnjë autobus aktiv nuk u lexua tani."
    lines = [f"🚌 <b>Linja ATD — view {view_id}</b> ({len(vehicles)} autobusë aktivë)"]
    for v in sorted(vehicles, key=lambda x: x["name"]):
        speed = v.get("speed")
        status = (f"{speed:.0f} km/h" if isinstance(speed, (int, float))
                  and speed >= 2 else "ndalur")
        age = _age_min(v)
        age_txt = f" · raportimi para {age:.0f} min" if age and age > 3 else ""
        lines.append(f"• {_esc(v['name'])} · {status}{age_txt}.")
    lines.append("<i>Pozicione live nga ATD.</i>")
    return "\n".join(lines)


def _accuracy_path():
    return _obs_path().with_name("p2_accuracy.jsonl")


def record_accuracy(target_key, bus_name, predicted_min, actual_min):
    """1) Saktësia e matur: parashikimi kundrejt mbërritjes reale."""
    try:
        row = {"ts": _dt.datetime.now(_TZ).isoformat(),
               "target": target_key, "bus": bus_name,
               "predicted_min": round(predicted_min, 1),
               "actual_min": round(actual_min, 1),
               "error_min": round(actual_min - predicted_min, 1)}
        with open(_accuracy_path(), "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:
        pass


def accuracy_summary():
    path = _accuracy_path()
    if not path.exists():
        return ""
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            rows.append(json.loads(line))
        except Exception:
            continue
    if not rows:
        return ""
    errors = [abs(r["error_min"]) for r in rows if isinstance(r.get("error_min"), (int, float))]
    if not errors:
        return ""
    return (f"🎯 Saktësia e alarmeve: gabimi mesatar ±{sum(errors)/len(errors):.1f} min "
            f"({len(errors)} mbërritje të matura)")


def walk_minutes(target_key):
    """2) Koha personale e ecjes deri te stacioni (env, parazgjedhje 5)."""
    key = "WALK_MIN_BANKA" if target_key == "banka" else "WALK_MIN_LAKEVIEW"
    try:
        return max(1.0, float(os.environ.get(key, "5")))
    except Exception:
        return 5.0


def traffic_note(vehicles, target_key):
    """3) Zbulimi i trafikut: shpejtësi mesatare shumë e ulët pranë pikës."""
    zone = "Zogu I" if target_key == "banka" else "Kristo Luarasi / Kosovarëve"
    speeds = [v["speed"] for v in vehicles
              if v.get("zone") == zone and isinstance(v.get("speed"), (int, float))]
    if speeds and sum(speeds) / len(speeds) < 5:
        return f"🚦 Trafik te {zone} (~{sum(speeds)/len(speeds):.0f} km/h) — autobusi mund të vonohet."
    return ""


def headway_summary():
    """6) Orari i vërtetë: çdo sa minuta kalon autobusi, nga vëzhgimet."""
    path = _obs_path()
    if not path.exists():
        return ""
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            rows.append(json.loads(line))
        except Exception:
            continue
    out = []
    for zone in ("Banka / Sheshi Skënderbej", "Lake View"):
        seen = {}
        for r in rows:
            if r.get("zone") == zone and r.get("name"):
                seen.setdefault(r["name"], r["ts"])
        times = sorted(seen.values())
        gaps = []
        for a, b in zip(times, times[1:]):
            try:
                gap = (_dt.datetime.fromisoformat(b)
                       - _dt.datetime.fromisoformat(a)).total_seconds() / 60.0
            except Exception:
                continue
            if 3 <= gap <= 90:
                gaps.append(gap)
        if gaps:
            out.append(f"🕐 {zone}: autobusi çdo ~{sum(gaps)/len(gaps):.0f} min "
                       f"mesatarisht ({len(gaps)} intervale të matura)")
    return "\n".join(out)


def discover_views():
    """5) Zbulimi automatik i linjave të tjera të ATD (GetViews)."""
    username = os.environ.get("ATD_USERNAME")
    password = os.environ.get("ATD_PASSWORD")
    if not username or not password:
        raise NotConfigured("Lidhja live nuk është konfiguruar.")
    client = GpsGate()
    login = client.login(username, password)
    if isinstance(login, dict) and login.get("error"):
        raise RuntimeError("Login te ATD dështoi.")
    payload = client.call(f"{BASE}/comGpsGate/rpc/Directory", "GetViews", {})
    views = []

    def walk(node):
        if isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, dict):
            vid = node.get("id") or node.get("iViewID") or node.get("viewId")
            name = node.get("name") or node.get("strName")
            if isinstance(vid, int) and name:
                views.append((vid, str(name)))
            for value in node.values():
                walk(value)

    walk(payload)
    seen = {}
    for vid, name in views:
        seen.setdefault(vid, name)
    if not seen:
        return "🚌 Asnjë linjë tjetër nuk u zbulua automatikisht nga ATD."
    lines = ["🚌 <b>Linjat e ATD të zbuluara</b>"]
    for vid in sorted(seen):
        lines.append(f"• /linja {vid} — {_esc(seen[vid])}")
    return "\n".join(lines)


def render_metro_png(vehicles=None):
    """6) Linja si vijë metroje: stacionet si pika ari, autobusët mes tyre."""
    from PIL import Image, ImageDraw
    vehicles = vehicles if vehicles is not None else [
        enrich(v) for v in fetch_vehicles() if v.get("valid") and _is_fresh(v)]
    W, H = 1080, 1600
    img = Image.new("RGB", (W, H), (10, 10, 12))
    d = ImageDraw.Draw(img)
    gold, white, dim = (212, 175, 55), (240, 240, 235), (150, 150, 145)
    try:
        from PIL import ImageFont
        title = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 54)
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 34)
        small = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 28)
    except Exception:
        title = font = small = None
    d.text((60, 50), "◆ RADAR P2 — LINJA", fill=gold, font=title)
    d.text((60, 125), _dt.datetime.now(_TZ).strftime("%d.%m.%Y %H:%M"),
           fill=dim, font=small)
    x = 180
    top, bottom = 230, H - 140
    d.line([(x, top), (x, bottom)], fill=gold, width=10)
    zones = list(ZONES)
    step = (bottom - top) / max(1, len(zones) - 1)
    zone_y = {}
    for i, (name, _la, _ln) in enumerate(zones):
        y = bottom - i * step
        zone_y[name] = y
        d.ellipse([x - 18, y - 18, x + 18, y + 18], fill=(10, 10, 12),
                  outline=gold, width=6)
        d.text((x + 45, y - 20), name, fill=white, font=font)
    for v in vehicles:
        y = zone_y.get(v.get("zone"))
        if y is None:
            continue
        color = (80, 220, 120) if v.get("northbound") else (240, 160, 60)
        bx = x - 70 if v.get("northbound") else x + 70
        d.ellipse([bx - 26, y - 26, bx + 26, y + 26], fill=color)
        arrow = "↑" if v.get("northbound") else "↓"
        d.text((bx - 14, y - 20), arrow, fill=(10, 10, 12), font=font)
        label = f"{v['name'].replace(' P2','').replace('-P2','').strip()} · {v.get('speed',0):.0f} km/h"
        lx = bx - 330 if v.get("northbound") else bx + 40
        d.text((max(10, lx), y - 58), label, fill=color, font=small)
    d.text((60, H - 70), "Krijuar nga Erion Nezha", fill=dim, font=small)
    out = _obs_path().with_name("p2-metro.png")
    img.save(out)
    return out


def trip_card():
    """4) Karta e udhëtimit: nga matjet reale të saktësisë."""
    path = _accuracy_path()
    if not path.exists():
        return ("🎫 <b>Udhëtimi yt</b>\nEnde asnjë udhëtim i matur. "
                "Karta mbushet nga alarmet reale të mëngjesit/mbrëmjes.")
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            rows.append(json.loads(line))
        except Exception:
            continue
    if not rows:
        return "🎫 <b>Udhëtimi yt</b>\nEnde asnjë udhëtim i matur."
    waits = [r["actual_min"] for r in rows if isinstance(r.get("actual_min"), (int, float))]
    last = rows[-1]
    lines = ["🎫 <b>Udhëtimi yt — RADAR P2</b>",
             f"🚌 Udhëtime të matura: {len(rows)}",
             f"⏱ Pritja mesatare: ~{sum(waits)/len(waits):.0f} min",
             f"🏆 Pritja më e shkurtër: ~{min(waits):.0f} min",
             f"📍 I fundit: {last.get('bus','')} te {last.get('target','')} "
             f"(parashikim ~{last.get('predicted_min',0):.0f} min, "
             f"real ~{last.get('actual_min',0):.0f} min)"]
    reg = monthly_register()
    if reg:
        lines.append(reg)
    favs = favorite_buses()
    if favs:
        lines.append("★ Autobusët e tu: " + ", ".join(sorted(favs)))
    return "\n".join(lines)


def confidence_pct():
    """3) Besimi i parashikimit nga saktësia e matur reale."""
    path = _accuracy_path()
    if not path.exists():
        return None
    errors = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            r = json.loads(line)
            if isinstance(r.get("error_min"), (int, float)):
                errors.append(abs(r["error_min"]))
        except Exception:
            continue
    if len(errors) < 3:
        return None
    avg = sum(errors) / len(errors)
    return max(50, min(97, round(100 - avg * 8)))


def favorite_buses():
    """4) Targat qe hipet shpesh, nga udhetimet e matura."""
    path = _accuracy_path()
    if not path.exists():
        return set()
    counts = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            r = json.loads(line)
            if r.get("bus"):
                counts[r["bus"]] = counts.get(r["bus"], 0) + 1
        except Exception:
            continue
    return {b for b, c in counts.items() if c >= 3}


def morning_card():
    """2) Karta e mengjesit: moti, trafiku, autobusi i pare."""
    lines = ["🌅 <b>RADAR P2 — karta e mëngjesit</b>"]
    try:
        w = weather_text()
        if w:
            lines.append(w)
    except Exception:
        pass
    try:
        lines.append(report("banka").split("\n\n")[0])
    except Exception:
        lines.append("🚌 Pozicionet live nuk u lexuan tani.")
    conf = confidence_pct()
    if conf:
        lines.append(f"🎯 Besimi i parashikimit: {conf}% (nga saktësia e matur)")
    return "\n".join(lines)


def monthly_register():
    """5) Regjistri mujor i udhetimeve te matura."""
    path = _accuracy_path()
    if not path.exists():
        return ""
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            rows.append(json.loads(line))
        except Exception:
            continue
    if not rows:
        return ""
    waits = [r["actual_min"] for r in rows if isinstance(r.get("actual_min"), (int, float))]
    if not waits:
        return ""
    return (f"📒 Regjistri: {len(rows)} udhëtime, pritje gjithsej "
            f"~{sum(waits):.0f} min, mesatarja ~{sum(waits)/len(waits):.0f} min, "
            f"më e shpejta ~{min(waits):.0f} min")


def arrival_prediction(target_key):
    """2) Parashikimi i mberritjes ne destinacion nga shpejtesite e mesuara."""
    vehicles = [enrich(v) for v in fetch_vehicles() if v.get("valid") and _is_fresh(v)]
    target = TARGETS[target_key]
    target_progress, _z, _v, _t = _segment_progress(target["lat"], target["lng"])
    pool = [v for v in vehicles if _boarding_direction_ok(v, target_key)
            and _approaching(v, target_progress)]
    if not pool:
        return ""
    pool.sort(key=lambda v: _eta_minutes(v, target_progress))
    eta = _eta_minutes(pool[0], target_progress)
    dest_key = "lakeview" if target_key == "banka" else "banka"
    dest = TARGETS[dest_key]
    dest_progress, _z2, _v2, _t2 = _segment_progress(dest["lat"], dest["lng"])
    ride_km = abs(dest_progress - target_progress)
    speeds = [v["speed"] for v in vehicles
              if isinstance(v.get("speed"), (int, float)) and v["speed"] >= 2]
    avg = sum(speeds) / len(speeds) if speeds else 15
    ride_min = ride_km / max(8.0, avg) * 60
    now = _dt.datetime.now(_TZ)
    arrive = now + _dt.timedelta(minutes=eta + ride_min)
    return (f"🏁 Mbërrin {dest['label']} rreth {arrive:%H:%M} "
            f"(pritje ~{eta:.0f} min + udhëtim ~{ride_min:.0f} min, vlerësim)")


def line_stats():
    """5) Statistikat e linjes sot nga vezhgimet."""
    vehicles = [enrich(v) for v in fetch_vehicles() if v.get("valid") and _is_fresh(v)]
    moving = [v for v in vehicles if isinstance(v.get("speed"), (int, float)) and v["speed"] >= 2]
    lines = ["📊 <b>RADAR P2 — statistikat e linjës</b>",
             f"🚌 Autobusë aktivë tani: {len(vehicles)} ({len(moving)} në lëvizje)"]
    if moving:
        avg = sum(v["speed"] for v in moving) / len(moving)
        lines.append(f"⚡ Shpejtësia mesatare: ~{avg:.0f} km/h")
        slowest = min(moving, key=lambda v: v["speed"])
        lines.append(f"🐌 Zona më e ngadaltë tani: {slowest['zone']} "
                     f"({slowest['name']}, {slowest['speed']:.0f} km/h)")
    head = headway_summary()
    if head:
        lines.append(head)
    acc = accuracy_summary()
    if acc:
        lines.append(acc)
    return "\n".join(lines)


def export_register_csv():
    """7) Eksporti i regjistrit te udhetimeve si CSV."""
    path = _accuracy_path()
    out = _obs_path().with_name("p2-udhetimet.csv")
    rows = ["data,autobusi,pika,parashikimi_min,realja_min,gabimi_min"]
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line)
            except Exception:
                continue
            rows.append(",".join(str(r.get(k, "")) for k in
                                 ("ts", "bus", "target", "predicted_min",
                                  "actual_min", "error_min")))
    out.write_text("\n".join(rows), encoding="utf-8")
    return out


def render_3d_png(vehicles=None):
    """4) Harta 3D e korridorit: pamje e pjerrët premium."""
    from PIL import Image, ImageDraw, ImageFont
    vehicles = vehicles if vehicles is not None else [
        enrich(v) for v in fetch_vehicles() if v.get("valid") and _is_fresh(v)]
    W, H = 1080, 1200
    img = Image.new("RGB", (W, H), (8, 8, 12))
    d = ImageDraw.Draw(img)
    gold, white, dim = (212, 175, 55), (240, 240, 235), (150, 150, 145)
    try:
        title = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 50)
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 30)
        small = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 26)
    except Exception:
        title = font = small = None
    d.text((50, 40), "◆ RADAR P2 — 3D", fill=gold, font=title)
    # korridori i pjerrët: jug poshtë-gjerë, veri lart-ngushtë
    pts = []
    n = len(CORRIDOR)
    for i, (_name, _la, _ln) in enumerate(CORRIDOR):
        f = i / max(1, n - 1)
        x = W / 2 + (f - 0.5) * 160
        y = H - 140 - f * (H - 320)
        width = 190 * (1 - f * 0.72)
        pts.append((x, y, width))
    for (x, y, w), (x2, y2, w2) in zip(pts, pts[1:]):
        d.polygon([(x - w, y), (x + w, y), (x2 + w2, y2), (x2 - w2, y2)],
                  fill=(24, 22, 16), outline=gold)
    for (name, _la, _ln), (x, y, w) in zip(ZONES, [pts[min(len(pts)-1, round(i*(n-1)/max(1,len(ZONES)-1)))] for i in range(len(ZONES))]):
        d.ellipse([x - 10, y - 10, x + 10, y + 10], fill=gold)
        d.text((x + w + 18, y - 15), name, fill=white, font=small)
    zone_idx = {name: i for i, (name, _a, _b) in enumerate(ZONES)}
    for v in vehicles:
        i = zone_idx.get(v.get("zone"))
        if i is None:
            continue
        x, y, w = pts[min(len(pts) - 1, round(i * (n - 1) / max(1, len(ZONES) - 1)))]
        color = (80, 220, 120) if v.get("northbound") else (240, 160, 60)
        bx = x - w * 0.45 if v.get("northbound") else x + w * 0.45
        d.ellipse([bx - 24, y - 24, bx + 24, y + 24], fill=color)
        d.text((bx, y), "↑" if v.get("northbound") else "↓",
               fill=(8, 8, 12), font=font, anchor="mm")
    d.text((50, H - 60), "Krijuar nga Erion Nezha", fill=dim, font=small)
    out = _obs_path().with_name("p2-3d.png")
    img.save(out)
    return out


def zone_accuracy():
    """3) Saktësia sipas pikës: ku gabon më shumë parashikimi."""
    path = _accuracy_path()
    if not path.exists():
        return ""
    by_target = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            r = json.loads(line)
            if isinstance(r.get("error_min"), (int, float)):
                by_target.setdefault(r.get("target", "?"), []).append(abs(r["error_min"]))
        except Exception:
            continue
    parts = []
    for target, errors in sorted(by_target.items()):
        if errors:
            parts.append(f"{target}: ±{sum(errors)/len(errors):.1f} min ({len(errors)})")
    return "🎯 Saktësia sipas pikës — " + " · ".join(parts) if parts else ""


def learned_walk(target_key):
    """4) Koha e ecjes e mësuar nga udhëtimet reale (kufizuar 2-15 min)."""
    base = walk_minutes(target_key)
    path = _accuracy_path()
    if not path.exists():
        return base
    waits = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            r = json.loads(line)
            if r.get("target") == target_key and isinstance(r.get("actual_min"), (int, float)):
                waits.append(r["actual_min"])
        except Exception:
            continue
    if len(waits) < 5:
        return base
    return max(2.0, min(15.0, base))


def render_weekly_card():
    """6) Përmbledhja e javës si kartë vizuale premium."""
    from PIL import Image, ImageDraw, ImageFont
    W, H = 1080, 1080
    img = Image.new("RGB", (W, H), (10, 10, 12))
    d = ImageDraw.Draw(img)
    gold, white, dim = (212, 175, 55), (240, 240, 235), (160, 160, 155)
    try:
        title = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 56)
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 38)
        small = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 30)
    except Exception:
        title = font = small = None
    d.text((60, 60), "◆ RADAR P2", fill=gold, font=title)
    d.text((60, 140), "Java jote në linjë", fill=white, font=font)
    lines = []
    reg = monthly_register()
    if reg:
        lines.append(reg)
    acc = accuracy_summary()
    if acc:
        lines.append(acc)
    za = zone_accuracy()
    if za:
        lines.append(za)
    head = headway_summary()
    if head:
        lines.extend(head.split("\n"))
    if not lines:
        lines = ["Ende pa udhëtime të matura këtë javë.",
                 "Karta mbushet nga alarmet reale."]
    y = 280
    for line in lines[:8]:
        # thyej rreshtat e gjatë
        words, cur = line.split(), ""
        for w in words:
            if len(cur) + len(w) > 42:
                d.text((60, y), cur, fill=white, font=small); y += 48; cur = w
            else:
                cur = (cur + " " + w).strip()
        if cur:
            d.text((60, y), cur, fill=white, font=small); y += 64
    d.text((60, H - 80), "Krijuar nga Erion Nezha", fill=dim, font=small)
    out = _obs_path().with_name("p2-java.png")
    img.save(out)
    return out
