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
import urllib.request

BASE = "https://bus.atd-grp.com"
VIEW_ID = 191  # P2

# Pikat e hipjes se pronarit (lat, lng).
TARGETS = {
    "banka": {"label": "Banka e Shqipërisë", "lat": 41.32750, "lng": 19.81870},
    "lakeview": {"label": "Lake View", "lat": 41.31328, "lng": 19.81528},
}


class NotConfigured(Exception):
    pass


def parse_json_rpc(text):
    """GpsGate mund te ktheje JSON me mbetje pas tij (verifikuar live
    2026-12-10: JSONDecodeError ne char 3928). Lexo objektin e pare
    JSON nga teksti, duke injoruar cdo gje para/pas tij."""
    start = text.find("{")
    if start < 0:
        raise ValueError("Pergjigja e ATD nuk permban JSON.")
    obj, _end = json.JSONDecoder().raw_decode(text[start:])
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
        body = json.dumps(
            {"id": self._id, "method": method, "params": params}
        ).encode()
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "X-JSON-RPC": method,
            },
            method="POST",
        )
        with self.opener.open(req, timeout=30) as resp:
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
                    found.append(
                        {
                            "name": node.get("name") or node.get("username")
                            or str(node.get("id", "?")),
                            "lat": float(pos["lat"]),
                            "lng": float(pos["lng"]),
                            "speed": vel.get("speed"),
                            "heading": vel.get("heading"),
                            "utc": tp.get("utc"),
                            "valid": tp.get("valid", True),
                        }
                    )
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
CORRIDOR = [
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
            zone = name_a if t < 0.5 else name_b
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
        return "drejt qendrës ↑"
    if vehicle.get("northbound") is False:
        return "drejt jugut ↓"
    return "drejtimi i panjohur"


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
    return dist_km / eff * 60.0


def fetch_vehicles():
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
    return extract_vehicles(client.latest_by_view())



def report(target_key):
    target = TARGETS[target_key]
    target_progress, _zone, _vec, _total = _segment_progress(
        target["lat"], target["lng"])
    vehicles = [enrich(v) for v in fetch_vehicles() if v.get("valid")]
    if not vehicles:
        return "🚌 RADAR P2: asnjë autobus aktiv nuk u lexua tani."

    approaching = [v for v in vehicles if _approaching(v, target_progress)]
    if target_key == "lakeview":
        approaching = [v for v in approaching if v.get("northbound")]
    approaching.sort(key=lambda v: _eta_minutes(v, target_progress))

    lines = [f"🚌 <b>RADAR P2 — {target['label']}</b>",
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
            f"vlerësim ~{eta:.0f} min · {_status(first)} · {_direction(first)}")
        lines.append(advice)
        if len(approaching) > 1:
            nxt = approaching[1]
            lines.append(
                f"⏭ <b>Tjetri pas tij:</b> {_esc(nxt['name'])} · {nxt['zone']} · "
                f"vlerësim ~{_eta_minutes(nxt, target_progress):.0f} min · "
                f"{_status(nxt)}")
    else:
        lines.append("⏭ Asnjë autobus nuk po i afrohet pikës tënde tani.")

    lines.append("")
    lines.append("<b>—— Linja e plotë P2 (jug → veri) ——</b>")
    by_zone = {}
    for v in sorted(vehicles, key=lambda x: x["progress_km"]):
        by_zone.setdefault(v["zone"], []).append(v)
    for zone_name, _lat, _lng in CORRIDOR:
        marker = " 📍 <b>TI JE KËTU</b>" if zone_name == TARGET_ZONE[target_key] else ""
        lines.append(f"<b>{zone_name}</b>{marker}")
        zone_buses = by_zone.get(zone_name, [])
        if not zone_buses:
            lines.append("   · —")
        for v in zone_buses:
            eta_txt = ""
            if _approaching(v, target_progress) and (
                    target_key != "lakeview" or v.get("northbound")):
                eta_txt = f" · ~{_eta_minutes(v, target_progress):.0f} min te ti"
            lines.append(
                f"   🚌 {_esc(v['name'])} · {_direction(v)} · "
                f"{_status(v)}{eta_txt}")
    lines.append("")
    lines.append(
        "<i>Pozicionet janë live nga ATD; zonat dhe minutat janë vlerësime "
        "nga korridori i verifikuar — ATD nuk jep ndalesa as ETA zyrtare.</i>")
    return "\n".join(lines)
