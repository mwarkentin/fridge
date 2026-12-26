"""The rules Add art (public/add/) must keep, as the import script had them.

The import script (scripts/fridge.py, retired) brought the first pieces in,
and the fridge recognises a piece by the fingerprint it gave it. So Add art
names pieces, reads dates and titles from file names, reads photo dates and
finds blank pages exactly as the script did, and tests/test_add_art.py runs
both on the same generated files. This is only what those checks need,
copied line for line from the script: change it only together with
public/add/, and never in a way that changes a fingerprint, or pieces
already on the fridge would come in again.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import pillow_heif
import pypdfium2 as pdfium
from PIL import Image, ImageOps

pillow_heif.register_heif_opener()

# Words scanners and cameras put in file names that make poor titles.
NOT_TITLES = {"scan", "scanned", "img", "image", "photo", "dsc", "pxl", "untitled", "copy", "final", "art", "artwork", "page", "document", "doc"}

MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
DAY = re.compile(r"(?<!\d)((?:19|20)\d{2})[-_. ]?(0[1-9]|1[0-2])[-_. ]?(0[1-9]|[12]\d|3[01])(?!\d)")
MONTH = re.compile(r"(?<!\d)((?:19|20)\d{2})[-_. ](0[1-9]|1[0-2])(?!\d)")
MONTH_NAME = re.compile(r"(?i)\b(jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?[-_ ,]*((?:19|20)\d{2})(?!\d)")
YEAR = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)")
# A filing label: in "2024-05-29 Ada School Art Bundle rocket", what comes
# before it (kid, nickname, school) is filing, and the title follows it.
LABEL = re.compile(r"(?i)(?<![a-z])(?:art[-_ ]+)?bundle(?![a-z])")


# ---- What a file name says ----
def date_in(text: str) -> tuple[str, str] | None:
    """The most specific date in some text, as (YYYY-MM-DD, precision).

    A month alone is stored as the 15th and a year alone as July 1st, so ages
    come out close; the precision tells the page to show only what's known.
    """
    for m in DAY.finditer(text):
        try:
            return date(int(m[1]), int(m[2]), int(m[3])).isoformat(), "day"
        except ValueError:
            pass
    if m := MONTH.search(text):
        return f"{m[1]}-{m[2]}-15", "month"
    if m := MONTH_NAME.search(text):
        return f"{m[2]}-{MONTHS.index(m[1].lower()[:3]) + 1:02d}-15", "month"
    if m := YEAR.search(text):
        return f"{m[1]}-07-01", "year"
    return None



def photo_date(path: Path) -> str | None:
    try:
        with Image.open(path) as im:
            exif = im.getexif()
            raw = exif.get_ifd(0x8769).get(36867) or exif.get(306)
    except Exception:
        return None
    m = re.match(r"(\d{4}):(\d{2}):(\d{2})", str(raw or ""))
    try:
        return date(int(m[1]), int(m[2]), int(m[3])).isoformat() if m else None
    except ValueError:
        return None


def name_pattern(name: str) -> re.Pattern:
    return re.compile(rf"(?i)(?<![a-z]){re.escape(name)}(?:'s|s)?(?![a-z])")


def short_for(word: str, name: str) -> bool:
    """Whether word is a short form of name, as Theo is of Theodora. Four
    letters at least, so "The" and "And" stay in titles."""
    word = re.sub(r"['’]s$", "", word.lower())
    return len(word) >= 4 and name.lower().startswith(word)


def title_from(stem: str, owner: str | None) -> str:
    """A title from the file name, without its date, the owner's name (or a
    short form of it), camera and scanner words, or anything before a filing
    label such as "Art Bundle". Other kids' names stay: "me and Bo"."""
    t = stem
    for rx in (DAY, MONTH, MONTH_NAME, YEAR):
        t = rx.sub(" ", t)
    labels = list(LABEL.finditer(t))
    if labels:
        t = t[labels[-1].end():]
    if owner:
        t = name_pattern(owner).sub(" ", t)
    words = [w for w in re.sub(r"[-_.()\[\]]+", " ", t).split() if w.lower() not in NOT_TITLES]
    if owner:
        words = [w for w in words if not short_for(w, owner)]
    words = [w for w in words if not (w.isdigit() and len(w) >= 3)]  # camera counters like 1234
    if all(w.isdigit() for w in words):
        return ""  # "Scan 3"
    t = " ".join(words)
    return t[:1].upper() + t[1:]



# ---- Images ----
def open_image(path: Path) -> Image.Image:
    """The picture, the right way up, in RGB on white."""
    im = Image.open(path)
    im.load()
    im = ImageOps.exif_transpose(im)
    if im.mode in ("RGBA", "LA", "P", "PA"):
        im = im.convert("RGBA")
        flat = Image.new("RGB", im.size, "white")
        flat.paste(im, mask=im.getchannel("A"))
        return flat
    return im if im.mode == "RGB" else im.convert("RGB")


# ---- Looking at pages ----
# Scanners often put several pieces in one PDF, a page each. Each page is
# measured on a small render: how much of it isn't bare paper ("ink"), and
# how much of that is clearly coloured. Kids' art mostly is; documents and
# pencil drawings aren't, so plain pages are the ones to look at. On sample
# drawings the coloured share was 0.19 and up; on documents, even one with a
# coloured logo, 0.02 or less.
BLANK_INK = 0.004  # under 0.4% of the page marked
ART_SHARE = 0.10  # at least a tenth of the marks clearly coloured


@dataclass
class Page:
    number: int  # from 1
    count: int
    size_in: tuple[float, float] | None
    ink: float
    coloured: float
    thumb: Image.Image

    @property
    def kind(self) -> str:
        if self.ink < BLANK_INK:
            return "blank"
        return "art" if self.coloured >= ART_SHARE else "plain"


def measure(im: Image.Image) -> tuple[float, float]:
    """(share of the page that isn't paper, share of those marks clearly
    coloured). The paper is the commonest colour, so construction paper
    counts as paper."""
    small = im.convert("RGB")
    small.thumbnail((200, 200))
    px = list(small.get_flattened_data())
    paper = Counter((r >> 4, g >> 4, b >> 4) for r, g, b in px).most_common(1)[0][0]
    pr, pg, pb = ((c << 4) + 8 for c in paper)
    marks = [(r, g, b) for r, g, b in px if (r - pr) ** 2 + (g - pg) ** 2 + (b - pb) ** 2 > 60**2]
    if not marks:
        return 0.0, 0.0
    coloured = sum(1 for m in marks if max(m) - min(m) >= 48)
    return len(marks) / len(px), coloured / len(marks)


def survey_file(path: Path) -> list[Page]:
    """Every page of a PDF, or the one picture, measured, with a small preview."""
    if path.suffix.lower() != ".pdf":
        im = open_image(path)
        im.thumbnail((320, 320))
        return [Page(1, 1, None, *measure(im), thumb=im)]
    pdf = pdfium.PdfDocument(str(path))
    try:
        pages = []
        for i in range(len(pdf)):
            w, h = pdf[i].get_size()
            im = pdf[i].render(scale=min(1.0, 320 / max(w, h))).to_pil().convert("RGB")
            pages.append(Page(i + 1, len(pdf), (w / 72, h / 72), *measure(im), thumb=im))
        return pages
    finally:
        pdf.close()


def page_hash(file_hash: str, number: int) -> str:
    """A page's own identity, so each page of a PDF is remembered by itself."""
    return hashlib.sha256(f"{file_hash}:page {number}".encode()).hexdigest()


def piece_id(file_hash: str, page: Page) -> str:
    """The source hash of that page's piece: the page's own for a PDF of
    several pages, the file's otherwise."""
    return page_hash(file_hash, page.number) if page.count > 1 else file_hash


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()

