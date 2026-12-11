import io
import shutil

import pytest

from src.app.worship.services.lyric_index import MAX_BYTES, clean_pdf_text, extract
from src.app.worship.services.lyric_search import ranked_lyrics


def test_normalizes_and_excludes_licensing_metadata():
    assert clean_pdf_text("VERSE 1\nRighteóus!\nChorus 1\nHope and mercy.\nCCLI #1\n© 1999 Publisher") == (
        " righteous hope and mercy "
    )


@pytest.mark.skipif(not all(shutil.which(cmd) for cmd in ("pdftotext", "prlimit")),
                    reason="requires the runtime PDF extractor")
def test_extractor_skips_invalid_and_oversized_files():
    assert extract(io.BytesIO(b"not a pdf")) == ""
    assert extract(io.BytesIO(b"%" * (MAX_BYTES + 1))) == ""


def test_search_ignores_empty_queries_and_bounds_term_count():
    assert ranked_lyrics("...") is None
    assert ranked_lyrics(" ".join(["word"] * 13)) is None
