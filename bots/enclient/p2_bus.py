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
    vehicles = [v for v in fetch_vehicles() if v.get("valid")]
    if not vehicles:
        return "🚌 RADAR P2: asnjë autobus aktiv nuk u lexua tani."
    ranked = sorted(vehicles, key=lambda v: estimate_minutes(v, target))
    lines = [f"🚌 <b>RADAR P2 — {target['label']}</b>"]
    for v in ranked[:3]:
        mins = estimate_minutes(v, target)
        speed = v.get("speed")
        speed_txt = f"{speed:.0f} km/h" if isinstance(speed, (int, float)) else "—"
        lines.append(
            f"• <b>{v['name']}</b> — vlerësim ~{mins:.0f} min, {speed_txt}"
        )
    lines.append("<i>Vlerësim nga pozicioni live; ATD nuk jep ETA zyrtare.</i>")
    return "\n".join(lines)
