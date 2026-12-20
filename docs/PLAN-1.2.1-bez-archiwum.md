# Fuel Tracker 1.2.1 — bez nocnego archiwum zdjęć

Nocna kopia pakowała codziennie wszystkie zdjęcia paragonów do `.tar.gz` (7 kopii, razem ok. 700 MB).
Zdjęcia są już w backupie Home Assistant (folder `share`), a przywracanie w add-onie z archiwum nie korzystało.

- `nightly_backup()` robi tylko kopię bazy `.db` (retencja 7 bez zmian) i usuwa stare archiwa zdjęć.
- Rollback: instalacja 1.2.0.
