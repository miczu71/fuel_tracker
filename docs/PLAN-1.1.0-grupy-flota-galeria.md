# Fuel Tracker 1.1.0 — grupy na dowodzie Flota + wybór zdjęcia z galerii

## Kontekst
1. Dowód wydania „KARTA FLOTA ORLEN” bywa wielopozycyjny: `Nr grupy 0003` = paliwo, `Nr grupy 0012` = płyny
   (a „Kwota” to suma wszystkich grup). Prompt w
   `receipts.py` opisuje Flotę jako jedną parę Kwota/Ilość, więc model najpewniej bierze łączną Kwotę jako
   paliwo, a to zawyża limit firmy. Do limitu (`budget_left_month` ← tylko tankowania z karty) ma iść
   samo paliwo. Płyny mają osobną ścieżkę: wydatek kategorii „Płyny” (checkbox `receipt-extras` w formularzu,
   kubełek `fluids` w statystykach). Ta ścieżka już istnieje, więc wystarczy dobrze rozdzielić pozycje.
2. Przycisk „Zeskanuj paragon” ma `capture="environment"`, więc teraz otwiera tylko aparat. Potrzebny jest
   drugi przycisk z wyborem z galerii.

Repo: `/config/addons/fuel_tracker` (commit w `/config`) + sync do `~/dev/fuel_tracker` (publiczne
`miczu71/fuel_tracker`, `main`) → release. Wersja 1.0.0 → **1.1.0**.

## Krok 0 — diagnoza (tylko odczyt)
Wysyłam zdjęcie z rozmowy do obecnego `receipts.analyze()` przez freellmapi
(`! secret-run freellmapi -- …`; skrypt wypisuje tylko `fuel_total`, `fuel_volume_l` i `non_fuel_items`).
Tak potwierdzę hipotezę, że łączna Kwota trafia do paliwa. Zdjęcie zostaje lokalnie i nie trafia do repo (numer karty).

## Krok 1 — `fuel_tracker/receipts.py` (TDD)
- `STRUCTURE`: nowe pole `fleet_groups: [{group: str, quantity: number, value: number}]`, które opisuje
  pozycje „Nr grupy / Ilość / Wartość” z dowodu Flota (pusta lista przy innych formatach). Pole jest
  opcjonalne, więc stare odpowiedzi nadal przechodzą.
- `PROMPT`: dowód Flota może mieć kilka pozycji „Nr grupy”, a każdą wypisuje się w `fleet_groups`.
  Mapowania grup nie zostawiam modelowi, robi je kod.
- Stałe: `FLEET_FUEL_GROUPS = {"0003"}`, `FLEET_GROUP_NAMES = {"0012": "Płyny"}`.
- `normalize()`: gdy `fleet_groups` zawiera grupę paliwową, wtedy `volume_l`/`total_cost` pochodzą z niej
  (cena/L wyliczona). Pozostałe grupy idą do `non_fuel_items` jako `"Płyny"` (nieznana grupa: `"Grupa 0xxx"`),
  a ich `non_fuel_items` od modelu pomijam, żeby nie liczyć tego samego dwa razy. Gdy brak grup albo brak
  grupy paliwowej, zostaje dzisiejsze zachowanie.
- Testy w `tests/test_receipts.py` na syntetycznych liczbach (repo publiczne): mieszany dowód (paliwo
  i płyny osobno, cena = wartość/litry), sama grupa 0003, nieznana grupa, brak `fleet_groups` (regresja).

Formularz bez zmian. Istniejący checkbox „Dodaj też wydatek »Płyny«” tworzy wpis w kategorii Płyny, który
nie wchodzi do limitu.

## Krok 2 — aparat i galeria (`templates/fillup_form.html`, `static/app.js`)
- Dwa przyciski w `scan-row`: „Zrób zdjęcie” (`#receipt-camera`, `capture="environment"`) i „Z galerii”
  (`#receipt-gallery`, bez `capture`). Ikony jako inline SVG (mdi camera / image), więc emoji 📷 znika.
- `app.js`: handler `change` wydzielony do funkcji i podpięty do obu inputów. Reszta logiki skanu bez zmian.
- Nazwa assetu: po zmianie `app.js` sprawdzam cache-busting (`?v=` w `base.html`), bo memo
  `feedback_mobile_webview_cache` mówi, że WebView trzyma stary JS.

## Krok 3 — wydanie (skill `addon-conventions` → `simplify` → `code-review` → `release`)
`config.yaml` 1.1.0, CHANGELOG, `pytest` zielony, commit `/config` + sync `~/dev/fuel_tracker`, tag/release
v1.1.0 (opublikowany), update Supervisora `f123e1f2_fuel_tracker`.

## Weryfikacja
- `cd /config/addons/fuel_tracker/fuel_tracker && python -m pytest -q` daje komplet zielony.
- Ponawiam krok 0 na nowym kodzie: `normalize()` powinien zwrócić paliwo i płyny osobno, zgodnie z pozycjami grup.
- Na żywo (Playwright direct-IP, `reference_addon_playwright_direct_ip`): badge `v1.1.0`, oba przyciski
  widoczne. Upload zdjęcia przez input galerii wypełnia formularz kwotą samego paliwa i pokazuje checkbox Płyny. Tankowania testowego nie zapisuję.
- Na telefonie (user) sprawdzasz, czy „Zrób zdjęcie” otwiera aparat, a „Z galerii” galerię.

## Rollback
Supervisor: przywrócenie 1.0.0 (`git revert` + wydanie 1.1.1 albo kopia przed aktualizacją). Migracji bazy nie ma.
