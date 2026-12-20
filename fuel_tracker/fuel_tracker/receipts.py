"""Parser paragonów ze zdjęcia — łańcuch trzech providerów vision (0.15.0,
docs/PLAN-0.15.0-vision.md) + normalizacja wyniku.

Zdjęcie ląduje w <backup_share>/attachments/ (katalog widoczny też
z kontenera HA core jako /share/...). analyze() próbuje po kolei:
1. Gemini bezpośrednio (fuel_tracker.vision.call_gemini) — primary,
2. lokalny router freellmapi (fuel_tracker.vision.call_local) — fallback,
3. llmvision.image_analyzer przez HA (provider wykrywany automatycznie
   przez config_entries) — ostatnie ogniwo, bez własnych opcji add-onu.
Ogniwo, które zawiedzie, oddaje głos następnemu; ReceiptError dopiero gdy
WSZYSTKIE zawiodą, z powodami wszystkich prób sklejonymi w jeden komunikat.

Dwa znane formaty ORLEN (próbki w tests/fixtures/):
- paragon fiskalny: nazwa paliwa, litry × cena/L, sekcja VAT;
- "DOWÓD WYDANIA - KARTA FLOTA ORLEN" (niefiskalny): Kwota, Ilość,
  Stan licznika (przebieg!), bez ceny/L i bez nazwy paliwa.

Adres stacji (0.16.0, docs/PLAN-0.16.0-stations.md): oba formaty mają adres
STACJI osobno od adresu centrali spółki (paragony ORLEN pokazują centralę
w Płocku na górze — trzeba ją pominąć). station_brand/street/city/postcode/
ref idą do stations.resolve_station() w web.py, żeby stacja powstała
z realnym adresem zamiast pozycji telefonu.

0.16.1 (docs/PLAN-0.16.1-fixes.md): normalize() już NIE składa nazwy stacji
(stations.compose_name) i nie importuje modułu stations — to jedyne miejsce,
które ma o tym decydować, jest resolve_station() (patrz jej docstring
"jedyne miejsce, które decyduje"); dwa moduły składające tę samą nazwę
dryfowałyby przy każdej zmianie konwencji. normalize() zwraca surowe
station_name + pola station_* — web.py bierze nazwę z resolve_station,
z odwrotem na station_name tylko gdy adres się nie ustalił. Przy okazji
kanonizacja station_brand/street/city (_canon_brand/_canon_place) — paragony
drukują je WERSALIKAMI ("ORLEN", "BĘDZINO"), a stations.py dopasowuje po
dokładnym stringu (SQLite `=` jest wrażliwe na wielkość liter), więc bez tego
ten sam fizyczny obiekt tworzył dwie stacje zależnie od tego, jak model
danego dnia oddał wielkość liter.
"""
from __future__ import annotations

import json
import logging
import os
import re
import uuid
from datetime import datetime
from pathlib import Path

from . import ha_client, vision

logger = logging.getLogger(__name__)

_ALLOWED_EXT = {".jpg", ".jpeg", ".png", ".webp"}
_MAX_SIDE = 2000

# Modele wypróbowywane po kolei na ogniwach gemini/llmvision, gdy pierwszy
# padnie (wyczerpana dzienna quota konkretnego modelu itp.) — paragon FLOTA
# parsują identycznie (zweryfikowane 2026-07-07, ponownie 2026-08-14).
# gemini-2.5-flash-lite USUNIĘTY 0.15.0: HTTP 404 „no longer available to
# new users" na nowych kluczach (zmierzone empirycznie) — jedyny „zapasowy"
# model był od jakiegoś czasu martwy, patrz docs/PLAN-0.15.0-vision.md.
MODELS = ("gemini-3.1-flash-lite", "gemini-3.5-flash-lite")

# Grupy towarowe na dowodzie wydania FLOTA ("Nr grupy"). Tylko grupy paliwowe
# liczą się do tankowania (i limitu firmy); reszta to osobny wydatek.
FLEET_FUEL_GROUPS = {"0003"}
FLEET_GROUP_NAMES = {"0012": "Płyny"}

# Schemat wymuszany na modelu (llmvision structure). Bez additionalProperties
# — Gemini structured output nie przyjmuje tego pola w każdym wariancie.
STRUCTURE = {
    "type": "object",
    "properties": {
        "receipt_type": {
            "type": "string",
            "description": "fiscal | fleet_card | other",
        },
        "station_name": {"type": "string",
                         "description": "Pełny nagłówek stacji z paragonu"},
        "station_brand": {"type": "string",
                          "description": "Sieć, np. 'Orlen', 'BP', 'Shell'. "
                                         "'' gdy brak"},
        "station_street": {"type": "string",
                           "description": "Ulica z numerem stacji, np. "
                                          "'Maślicka 218', 'Będzino 87'. "
                                          "'' gdy brak"},
        "station_city": {"type": "string",
                         "description": "Miasto/miejscowość STACJI (nie "
                                        "centrali spółki). '' gdy brak"},
        "station_postcode": {"type": "string",
                             "description": "Kod pocztowy stacji, np. "
                                            "'76-037'. '' gdy brak"},
        "station_ref": {"type": "string",
                        "description": "Numer stacji z paragonu (np. 'nr "
                                       "4282'), sam numer. '' gdy brak"},
        "date": {"type": "string", "description": "YYYY-MM-DD"},
        "time": {"type": "string", "description": "HH:MM, 24h"},
        "odometer_km": {"type": "integer",
                        "description": "Stan licznika, 0 gdy brak"},
        "fuel_name": {"type": "string",
                      "description": "Nazwa paliwa z paragonu, '' gdy brak"},
        "fuel_volume_l": {"type": "number"},
        "fuel_price_per_l": {"type": "number",
                             "description": "0 gdy brak na paragonie"},
        "fuel_total": {"type": "number"},
        "currency": {"type": "string", "description": "Kod ISO, np. PLN"},
        "fleet_groups": {
            "type": "array",
            "description": "Tylko dowód wydania FLOTA: każda pozycja "
                           "'Nr grupy / Ilość / Wartość'. Inaczej []",
            "items": {
                "type": "object",
                "properties": {
                    "group": {"type": "string",
                              "description": "Nr grupy z zerami, np. '0003'"},
                    "quantity": {"type": "number"},
                    "value": {"type": "number"},
                },
                "required": ["group", "quantity", "value"],
            },
        },
        "non_fuel_items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "description": {"type": "string"},
                    "total": {"type": "number"},
                },
                "required": ["description", "total"],
            },
        },
    },
    "required": ["receipt_type", "date", "currency", "fuel_volume_l",
                 "fuel_total", "non_fuel_items", "fleet_groups"],
}

PROMPT = """Przeanalizuj zdjęcie paragonu ze stacji paliw (najpewniej Polska).
Rozpoznaj format:
1. Paragon fiskalny — pozycja paliwa z nazwą (np. EFECTA 95, VERVA ON),
   litrami i ceną za litr; sekcja VAT.
2. "DOWÓD WYDANIA - KARTA FLOTA ORLEN" (niefiskalny) — pola: Kwota,
   Ilość (litry), Stan licznika (przebieg w km), bez ceny za litr
   i bez nazwy paliwa. Może mieć KILKA pozycji "Nr grupy / Ilość /
   Wartość" — wypisz każdą osobno w fleet_groups (nie sumuj ich).
Wyciągnij dane wg schematu. Liczby z kropką dziesiętną, bez jednostek.
odometer_km wypełnij TYLKO gdy paragon ma stan licznika/przebieg — inaczej 0.
fuel_price_per_l = 0, gdy ceny za litr nie ma wprost na paragonie.
Pozycje niepaliwowe (AdBlue, płyn do spryskiwaczy, olej, akcesoria,
jedzenie) wypisz w non_fuel_items z kwotami brutto; nie wliczaj ich
do fuel_total. Gdy paragon jest wyłącznie za paliwo, non_fuel_items = [].

Adres STACJI, nie siedziby spółki. Na paragonach ORLEN pierwszy adres
(np. "09-411 PŁOCK, UL. CHEMIKÓW 7") to CENTRALA — pomiń go. Adres stacji
stoi niżej, przy linii "STACJA PALIW NR <numer> W <MIASTO>", np.
"BĘDZINO 87, 76-037 BĘDZINO". station_ref = numer z tej linii (sam numer,
bez "nr"), "" gdy paragon go nie ma. station_street/city/postcode to adres
STACJI wyciągnięty z tej samej linii, nie z nagłówka centrali."""


class ReceiptError(Exception):
    """Błąd zrozumiały dla użytkownika (zwracany w API)."""


def save_upload(file_storage, attach_dir: Path) -> str:
    """Zapisuje upload do katalogu załączników; zwraca nazwę pliku."""
    orig = getattr(file_storage, "filename", "") or ""
    ext = Path(orig).suffix.lower()
    if ext not in _ALLOWED_EXT:
        # WebView aparatu HA wysyła image/jpeg bez rozszerzenia.
        mime = (getattr(file_storage, "mimetype", "") or "").lower()
        ext = {"image/png": ".png", "image/webp": ".webp"}.get(mime, ".jpg")
    name = f"{datetime.now():%Y%m%d_%H%M%S}_{uuid.uuid4().hex[:8]}{ext}"
    attach_dir.mkdir(parents=True, exist_ok=True)
    file_storage.save(str(attach_dir / name))
    shrunk = shrink_image(attach_dir / name)
    if shrunk != name:
        (attach_dir / name).unlink()
    return shrunk


def shrink_image(path: Path) -> str:
    """Zmniejsza zdjęcie do _MAX_SIDE px i zapisuje jako JPEG; zwraca nazwę
    pliku. JPEG mieszczący się w limicie zostaje nietknięty (bez kolejnych
    strat przy każdym starcie). Błąd = oryginał zostaje. Przy zmianie
    rozszerzenia oryginał kasuje wywołujący."""
    target = path.with_suffix(".jpg")
    tmp = path.with_suffix(".tmp")
    try:
        from PIL import Image, ImageOps  # brak koła dla armv7

        with Image.open(path) as img:
            if img.format == "JPEG" and max(img.size) <= _MAX_SIDE:
                return path.name
            out = ImageOps.exif_transpose(img).convert("RGB")
        out.thumbnail((_MAX_SIDE, _MAX_SIDE))
        out.save(tmp, "JPEG", quality=85, optimize=True)
        os.replace(tmp, target)
        return target.name
    except Exception:
        logger.warning("Nie udało się zmniejszyć %s", path.name, exc_info=True)
        tmp.unlink(missing_ok=True)
        return path.name


def shrink_stored(conn, attach_dir: Path) -> None:
    """Zmniejsza zdjęcia zapisane przed 1.3.0 (idempotentne)."""
    if not attach_dir.is_dir():
        return
    for path in sorted(attach_dir.iterdir()):
        if path.suffix.lower() not in _ALLOWED_EXT:
            continue
        name = shrink_image(path)
        if name != path.name:
            conn.execute("UPDATE attachments SET filename = ? WHERE filename = ?",
                         (name, path.name))
            conn.commit()
            path.unlink()  # po commicie: baza nigdy nie wskazuje w próżnię


def _llmvision_attempt(image_path: str, provider: str, model: str) -> dict | None:
    """Jedna próba ogniwa llmvision (jeden model). None = porażka — HTTP
    błąd (ha_client.call_service już zwraca None na >=400, patrz ha_client.py)
    albo brak parsowalnego JSON w odpowiedzi. Naprawa 0.15.0: dawniej HTTP
    błąd przerywał całą analyze() natychmiast (call_service()->None->raise),
    więc pętla po MODELS w praktyce wykonywała się zawsze tylko raz."""
    resp = ha_client.call_service(
        "llmvision", "image_analyzer",
        {
            "provider": provider,
            "model": model,
            "message": PROMPT,
            "image_file": image_path,
            "include_filename": False,
            "target_width": 1280,
            "max_tokens": 1500,
            "response_format": "json",
            "structure": json.dumps(STRUCTURE, ensure_ascii=False),
        },
        return_response=True, timeout=90)
    if resp is None:
        return None
    data = resp.get("service_response") or {}
    parsed = data.get("structured_response")
    if isinstance(parsed, str):
        parsed = extract_json(parsed)
    if not isinstance(parsed, dict):
        parsed = extract_json(data.get("response_text") or "")
    return parsed if isinstance(parsed, dict) else None


def analyze(image_path: str, config: dict) -> dict:
    """Zdjęcie → surowy dict z modelu vision. Łańcuch trzech ogniw (0.15.0):
    gemini -> local (freellmapi) -> llmvision. config to podzbiór opcji
    Supervisora (gemini_api_key/gemini_model/local_llm_base_url/
    local_llm_api_key/local_llm_model) — puste pole = ogniwo pomijane.
    """
    config = config or {}
    reasons: list[str] = []

    gemini_key = (config.get("gemini_api_key") or "").strip()
    if gemini_key:
        configured = (config.get("gemini_model") or "").strip()
        models = ([configured] if configured else []) + [
            m for m in MODELS if m != configured]
        for model in models:
            try:
                return vision.call_gemini(
                    image_path, PROMPT, STRUCTURE,
                    api_key=gemini_key, model=model)
            except vision.VisionError as exc:
                logger.warning("receipts: gemini (%s) nieudane — %s", model, exc)
                reasons.append(str(exc))

    local_base = (config.get("local_llm_base_url") or "").strip()
    local_key = (config.get("local_llm_api_key") or "").strip()
    if local_base and local_key:
        model = (config.get("local_llm_model") or "gemini-3.1-flash-lite").strip()
        try:
            return vision.call_local(
                image_path, PROMPT, STRUCTURE,
                base_url=local_base, api_key=local_key, model=model)
        except vision.VisionError as exc:
            logger.warning("receipts: local (%s) nieudane — %s", model, exc)
            reasons.append(str(exc))

    provider = ha_client.find_config_entry("llmvision")
    if provider:
        for model in MODELS:
            parsed = _llmvision_attempt(image_path, provider, model)
            if parsed is not None:
                return parsed
            logger.warning("llmvision (%s): brak JSON/HTTP błąd w odpowiedzi", model)
        reasons.append("llmvision: żaden model nie zwrócił danych paragonu "
                       "(sprawdź logi HA — providera lub quotę)")
    else:
        reasons.append("llmvision: integracja nieskonfigurowana w HA")

    raise ReceiptError("; ".join(reasons))


def extract_json(text: str) -> dict | None:
    """Pierwszy obiekt JSON z tekstu (modele lubią płoty ```json)."""
    text = re.sub(r"```(?:json)?", "", text).strip()
    start = text.find("{")
    if start < 0:
        return None
    decoder = json.JSONDecoder()
    try:
        obj, _ = decoder.raw_decode(text[start:])
        return obj if isinstance(obj, dict) else None
    except ValueError:
        return None


def _num(v) -> float | None:
    """Liczba > 0 albo None (model daje 0/None dla braków, czasem stringi)."""
    try:
        f = float(str(v).replace(",", "."))
        return f if f > 0 else None
    except (TypeError, ValueError):
        return None


def _map_fuel(name: str) -> str | None:
    n = name.upper()
    if not n:
        return None
    if "LPG" in n:
        return "LPG"
    if "ON" in n.split() or "DIESEL" in n or "VERVA ON" in n:
        return "ON"
    if "98" in n or "100" in n:
        return "PB98"
    if "95" in n:
        return "PB95"
    return name.strip() or None


# Marki drukowane WERSALIKAMI na paragonie (0.16.1, Krok 3) — bez kanonizacji
# ten sam fizyczny Orlen tworzył dwie stacje ("Orlen" vs "ORLEN"), bo
# stations.py dopasowuje brand+ref i nazwę dokładnym stringiem. Fallback dla
# marek spoza mapy: .title() (poprawne dla większości polskich nazw).
_BRAND_CANON = {
    "ORLEN": "Orlen", "PKN ORLEN": "Orlen", "SHELL": "Shell", "BP": "BP",
    "LOTOS": "Lotos", "CIRCLE K": "Circle K", "MOYA": "MOYA", "AMIC": "AMIC",
    "MOL": "MOL", "AVIA": "Avia", "TOTAL": "Total",
}


def _canon_brand(brand: str | None) -> str | None:
    if not brand:
        return None
    return _BRAND_CANON.get(brand.strip().upper(), brand.strip().title())


def _canon_place(place: str | None) -> str | None:
    """Ulica/miasto z paragonu — .title() TYLKO gdy wejście jest w całości
    wersalikami (paragony drukują "BĘDZINO 87"; str.title() radzi sobie
    z polskimi znakami), inaczej zostaje bez zmian — nie psuje mieszanej
    pisowni, którą model czasem już oddaje poprawnie."""
    if not place:
        return None
    place = place.strip()
    return place.title() if place.isupper() else place


def _split_fleet_groups(groups) -> tuple | None:
    """Pozycje grup z dowodu FLOTA → (litry, kwota paliwa, pozycje
    niepaliwowe). None = nie wiadomo, co jest paliwem (brak grup albo brak
    grupy paliwowej przy nieznanych numerach), wtedy normalize() zostaje przy
    polach fuel_* z modelu. Dowód z samymi znanymi grupami niepaliwowymi
    zostawia paliwo puste."""
    if not isinstance(groups, list):
        return None
    volume = total = 0.0
    has_unknown = False
    others: list[dict] = []
    for g in groups:
        if not isinstance(g, dict):
            continue
        raw = g.get("group")
        if isinstance(raw, float):
            raw = int(raw)
        digits = re.sub(r"\D", "", str(raw or ""))
        value = _num(g.get("value"))
        if not digits or not value:
            continue
        code = digits.zfill(4)
        if code in FLEET_FUEL_GROUPS:
            volume += _num(g.get("quantity")) or 0
            total += value
        else:
            has_unknown = has_unknown or code not in FLEET_GROUP_NAMES
            others.append({
                "description": FLEET_GROUP_NAMES.get(code, f"Grupa {code}"),
                "total": value})
    if not total and (has_unknown or not others):
        return None
    return round(volume, 3) or None, round(total, 2) or None, others


def normalize(parsed: dict, default_fuel_type: str = "PB95") -> dict:
    """Surowy wynik modelu → pola formularza tankowania + wydatek Płyny."""
    volume = _num(parsed.get("fuel_volume_l"))
    price = _num(parsed.get("fuel_price_per_l"))
    total = _num(parsed.get("fuel_total"))
    non_fuel = parsed.get("non_fuel_items") or []
    fleet = _split_fleet_groups(parsed.get("fleet_groups"))
    if fleet:
        # Grupy są pewniejsze niż fuel_*/non_fuel_items: model potrafi wziąć
        # łączną Kwotę dowodu za paliwo.
        volume, total, non_fuel = fleet
        price = None
    # Dowód wydania FLOTA nie ma ceny/L; paragon bywa też bez sumy paliwa.
    if total and volume and not price:
        price = round(total / volume, 3)
    elif volume and price and not total:
        total = round(volume * price, 2)
    date = (str(parsed.get("date") or ""))[:10]
    time = (str(parsed.get("time") or ""))[:5]
    dt = ""
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
        dt = f"{date}T{time if re.fullmatch(r'[0-2]\d:[0-5]\d', time) else '12:00'}"
    items = []
    for i in non_fuel:
        cost = _num(i.get("total"))
        desc = (i.get("description") or "").strip()
        if cost and desc:
            items.append({"description": desc, "total": cost})
    odo = parsed.get("odometer_km")
    fuel = _map_fuel(str(parsed.get("fuel_name") or ""))
    station_brand = _canon_brand(parsed.get("station_brand"))
    station_street = _canon_place(parsed.get("station_street"))
    station_city = _canon_place(parsed.get("station_city"))
    station_postcode = (parsed.get("station_postcode") or "").strip() or None
    station_ref = (parsed.get("station_ref") or "").strip() or None
    # Surowy nagłówek stacji z modelu — TYLKO fallback, gdy paragon nie miał
    # rozbitego adresu. Nazwę docelową (konwencja "{ulica} {nr}, {miasto} -
    # {Marka}") ustala WYŁĄCZNIE stations.resolve_station() w web.py — patrz
    # docstring modułu, 0.16.1.
    station = (parsed.get("station_name") or "").strip() or None
    return {
        "receipt_type": parsed.get("receipt_type") or "other",
        "date": dt,
        "odometer": int(odo) if isinstance(odo, (int, float)) and odo > 0 else None,
        "volume_l": volume,
        "price_per_l": price,
        "total_cost": total,
        "fuel_type": fuel or default_fuel_type,
        "station": station,
        "station_brand": station_brand,
        "station_street": station_street,
        "station_city": station_city,
        "station_postcode": station_postcode,
        "station_ref": station_ref,
        "currency": ((parsed.get("currency") or "PLN").strip().upper()[:3]
                     or "PLN"),
        "non_fuel_items": items,
        "non_fuel_total": round(sum(i["total"] for i in items), 2),
    }
