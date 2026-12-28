"""Assemble downloads without carrying over source links, actions or annotations."""
from io import BytesIO
from math import isfinite

from pypdf import PdfReader, PdfWriter, Transformation
from reportlab.pdfgen.canvas import Canvas
from src.app.i18n import tr

NOTICE = "For the intended recipient only. Please do not print, copy, or forward this booklet."
PAGE = (595.28, 841.89)
NOTICE_STRIP = 30
GUTTER = 12
MAX_PAGES = 160


class InvalidBookletPdf(ValueError):
    pass


def build_pdf(sources: list[bytes], title: str) -> bytes:
    stamp_buffer = BytesIO()
    stamp = Canvas(stamp_buffer, pagesize=PAGE)
    stamp.setFillGray(.25)
    stamp.setFont("Helvetica", 8)
    stamp.drawCentredString(PAGE[0] / 2, 11, tr(NOTICE))
    stamp.save()
    footer = PdfReader(stamp_buffer).pages[0]
    output = PdfWriter()
    output.page_layout = "/TwoPageLeft"
    output.add_metadata({"/Title": title})

    def new_page():
        page = output.add_blank_page(*PAGE)
        page.merge_page(footer)
        return page

    for contents in sources:
        if not contents.startswith(b"%PDF-"):
            raise InvalidBookletPdf("A source sheet is not a PDF.")
        reader = PdfReader(BytesIO(contents))
        if reader.is_encrypted:
            raise InvalidBookletPdf("A source sheet is encrypted.")
        pages = reader.pages
        count = len(pages)
        if not count:
            raise InvalidBookletPdf("A source sheet has no pages.")
        spacer = count > 1 and len(output.pages) % 2 == 1
        if len(output.pages) + count + spacer > MAX_PAGES:
            raise InvalidBookletPdf(f"The booklet exceeds {MAX_PAGES} pages.")
        if spacer:
            new_page()
        for source in pages:
            # Retain the original print area, even if it extends past the crop box.
            source.pop("/Annots", None)
            source.cropbox = source.mediabox
            if source.rotation:
                source.transfer_rotation_to_content()
            box = source.mediabox
            width, height = float(box.width), float(box.height)
            if not all(isfinite(value) and value > 0 for value in (width, height)):
                raise InvalidBookletPdf("A source sheet has invalid page dimensions.")
            page_width, page_height = PAGE
            content_height = page_height - GUTTER - NOTICE_STRIP
            scale = min((page_width - GUTTER * 2) / width, content_height / height)
            left = (page_width - width * scale) / 2
            bottom = NOTICE_STRIP + (content_height - height * scale) / 2
            transform = (Transformation().translate(-float(box.left), -float(box.bottom))
                         .scale(scale).translate(left, bottom))
            new_page().merge_transformed_page(source, transform)
    buffer = BytesIO()
    output.write(buffer)
    return buffer.getvalue()
