"""Zmniejszanie zdjęć paragonów (1.3.0)."""
import sqlite3

import pytest
from PIL import Image

from fuel_tracker import receipts


def _img(path, size, fmt="JPEG", orientation=None):
    img = Image.new("RGB", size, "white")
    exif = Image.Exif()
    if orientation:
        exif[0x0112] = orientation
    img.save(path, fmt, exif=exif)
    return path


def test_large_photo_is_rotated_shrunk_and_stripped_of_exif(tmp_path):
    p = _img(tmp_path / "a.jpg", (4000, 3000), orientation=6)

    assert receipts.shrink_image(p) == "a.jpg"

    with Image.open(p) as out:
        assert out.size == (1500, 2000)
        assert not out.getexif()


def test_small_jpeg_is_left_untouched(tmp_path):
    p = _img(tmp_path / "a.jpg", (800, 600))
    before = p.read_bytes()

    receipts.shrink_image(p)

    assert p.read_bytes() == before


def test_broken_file_stays(tmp_path):
    p = tmp_path / "a.jpg"
    p.write_bytes(b"not an image")

    assert receipts.shrink_image(p) == "a.jpg"
    assert p.read_bytes() == b"not an image"
    assert list(tmp_path.iterdir()) == [p]


def test_shrink_stored_renames_converted_file_in_db(tmp_path):
    _img(tmp_path / "a.png", (3000, 1000), fmt="PNG")
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE attachments (filename TEXT)")
    conn.execute("INSERT INTO attachments VALUES ('a.png')")

    receipts.shrink_stored(conn, tmp_path)

    assert conn.execute("SELECT filename FROM attachments").fetchone() == ("a.jpg",)
    assert [f.name for f in tmp_path.iterdir()] == ["a.jpg"]


def test_shrink_stored_keeps_original_when_db_update_fails(tmp_path):
    _img(tmp_path / "a.png", (3000, 1000), fmt="PNG")
    conn = sqlite3.connect(":memory:")  # bez tabeli → UPDATE rzuca

    with pytest.raises(sqlite3.OperationalError):
        receipts.shrink_stored(conn, tmp_path)

    assert (tmp_path / "a.png").exists()
