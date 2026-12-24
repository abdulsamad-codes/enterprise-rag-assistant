"""Small PDF files for tests, built here so that no binary file is committed."""

import io

from pypdf import PdfReader, PdfWriter


def raw_pdf(*contents: bytes, letters: dict[int, str] | None = None) -> bytes:
    """One page for each content stream. `letters` says which text a font code stands for."""
    font = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica"
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>", b"", b""]
    if letters:
        pairs = "".join(
            f"<{code:02x}> <{text.encode('utf-16-be', 'surrogatepass').hex()}>\n"
            for code, text in letters.items()
        )
        cmap = (
            "begincmap\n1 begincodespacerange\n<00> <ff>\nendcodespacerange\n"
            f"{len(letters)} beginbfchar\n{pairs}endbfchar\nendcmap\n"
        ).encode()
        objects.append(_stream(cmap))
        font += b" /ToUnicode 4 0 R"
    objects[2] = font + b" >>"

    pages = []
    for content in contents:
        objects.append(_stream(content))
        objects.append(
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 3 0 R >> >> /Contents %d 0 R >>" % len(objects)
        )
        pages.append(b"%d 0 R" % len(objects))
    objects[1] = b"<< /Type /Pages /Count %d /Kids [%s] >>" % (len(pages), b" ".join(pages))

    data = b"%PDF-1.7\n"
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(len(data))
        data += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    start = len(data)
    data += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    data += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    data += b"trailer\n<< /Size %d /Root 1 0 R >>\n" % (len(objects) + 1)
    return data + b"startxref\n%d\n%%%%EOF\n" % start


def text_pdf(*pages: str, letters: dict[int, str] | None = None) -> bytes:
    """A PDF with one line of plain text on each page. An empty text gives an empty page."""
    return raw_pdf(
        *(b"BT /F1 12 Tf 72 700 Td (%s) Tj ET" % page.encode("ascii") if page else b"" for page in pages),
        letters=letters,
    )


def busy_pdf() -> bytes:
    """A small file whose one page unpacks to far more work than any real page."""
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(raw_pdf(b"BT /F1 12 Tf " + b"(a) Tj " * 6_000_000 + b"ET"))))
    writer.pages[0].compress_content_streams()
    return written(writer)


def locked_pdf(text: str, password: str) -> bytes:
    """A PDF that forbids printing. With an empty password, every viewer still opens it."""
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(text_pdf(text))))
    writer.encrypt(password, owner_password="owner", permissions_flag=0, algorithm="AES-256")
    return written(writer)


def written(writer: PdfWriter) -> bytes:
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def _stream(content: bytes) -> bytes:
    return b"<< /Length %d >>\nstream\n%s\nendstream" % (len(content), content)
