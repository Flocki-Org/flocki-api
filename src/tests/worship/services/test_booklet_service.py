from io import BytesIO
from types import SimpleNamespace as NS

from fastapi import HTTPException
from pypdf import PdfReader
from pytest import raises
from reportlab.pdfgen.canvas import Canvas

from src.app.users.routers.login import get_current_user
from src.app.worship.models.songs import SheetType
from src.app.worship.routers.booklet import router
from src.app.worship.services import bookletService as module
from src.app.worship.services.bookletPdf import NOTICE, build_pdf
from src.app.worship.services.bookletService import BookletCache, BookletService, BookletSong


def pdf(label, pages=1):
    buf = BytesIO()
    c = Canvas(buf)
    for page in range(1, pages + 1):
        c.drawString(20, 760, f"{label}-{page}")
        c.drawString(16, 3, "Original footer")
        c.showPage()
    c.save()
    return buf.getvalue()


def test_paginates_and_keeps_both_footers():
    result = PdfReader(BytesIO(build_pdf([pdf("ONE"), pdf("THREE", 3), pdf("NEXT"), pdf("TWO", 2)], "Test")))
    assert result.page_layout == "/TwoPageLeft"
    assert len(result.pages) == 8
    for page, expected in zip(result.pages, ["ONE-1", None, "THREE-1", "THREE-2", "THREE-3", "NEXT-1", "TWO-1", "TWO-2"]):
        text = page.extract_text()
        assert NOTICE in text
        if expected:
            assert expected in text and "Original footer" in text
        else:
            assert text.strip() == NOTICE
    assert len(PdfReader(BytesIO(build_pdf([pdf("FIRST", 3), pdf("LAST", 2)], "Spacer"))).pages) == 6


def service(monkeypatch):
    monkeypatch.setattr(module, "booklet_cache", BookletCache())
    instance = BookletService(None, None)
    charts = [NS(id=1, type="GUITAR", sheet_key="G", media_item=NS(id=11)),
              NS(id=2, type="GUITAR", sheet_key="D", media_item=NS(id=12)),
              NS(id=3, type="LYRICS", sheet_key="G", media_item=NS(id=13))]
    songs = {1: NS(id=1, name="First", song_key="G", sheets=charts),
             2: NS(id=2, name="Second", song_key="G", sheets=[])}
    monkeypatch.setattr(instance, "_get_songs", lambda ids: {k: v for k, v in songs.items() if k in ids})
    reads = []
    def read(doc, limit):
        reads.append(doc.id)
        return pdf(f"SHEET{doc.id}")
    monkeypatch.setattr(instance, "_read", read)
    return instance, songs, reads


def test_reuses_cache_and_invalidates_key_type_order_and_replacement(monkeypatch):
    instance, songs, reads = service(monkeypatch)
    entries = [BookletSong(1, "First")]
    start = instance.render(entries, SheetType.GUITAR, "Example", False)
    assert instance.render(entries, SheetType.GUITAR, "Example", False) == start
    assert reads == [11]
    instance.render([BookletSong(1, "First", "D")], SheetType.GUITAR, "Example", False)
    instance.render(entries, SheetType.LYRICS, "Example", False)
    assert reads == [11, 12, 13]
    first = instance.render([*entries, BookletSong(1, "First", "D")], SheetType.GUITAR, "Order", False)
    second = instance.render([BookletSong(1, "First", "D"), *entries], SheetType.GUITAR, "Order", False)
    assert b"%PDF-" in first and first != second
    songs[1].sheets[0].media_item.id = 14
    instance.render(entries, SheetType.GUITAR, "Example", False)
    assert reads[-1] == 14


def test_missing_is_explicit_and_does_not_fall_back_to_wrong_key(monkeypatch):
    instance, songs, reads = service(monkeypatch)
    entries = [BookletSong(1, "First", "F"), BookletSong(1, "First", "D")]
    with raises(HTTPException) as error:
        instance.render(entries, SheetType.GUITAR, "Example", False)
    assert error.value.status_code == 409
    assert error.value.detail == {"missing": ["1. First (F)"], "available": 1}
    assert reads == []
    instance.render(entries, SheetType.GUITAR, "Example", True)
    assert reads == [12]


def test_cache_enforces_bytes_and_expiry():
    now = [0]
    cache = BookletCache(max_bytes=4, max_entries=2, ttl=10, now=lambda: now[0])
    cache.put("a", b"aa")
    cache.put("b", b"bb")
    assert cache.get("a") == b"aa"
    cache.put("c", b"cc")
    assert cache.get("b") is None
    now[0] = 10
    assert cache.get("a") is None


def test_booklet_routes_both_require_sign_in():
    assert len(router.routes) == 2
    for route in router.routes:
        assert any(dependency.call is get_current_user for dependency in route.dependant.dependencies)
