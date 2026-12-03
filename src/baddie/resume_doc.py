"""Renders resumes and cover letters as text-based PDFs that ATS parsers can read."""

from datetime import date
from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape

from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import LETTER
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.platypus import Flowable, HRFlowable, Paragraph, SimpleDocTemplate, Spacer

REGULAR, BOLD, ITALIC = "Times-Roman", "Times-Bold", "Times-Italic"
# Font sizes to try, largest first, so a resume always stays on one page when it can.
FONT_SIZES = (11, 10.75, 10.5, 10.25)
NAME_SIZE = 16
LEADING_RATIO = 1.15
# ReportLab adds 6pt of padding inside each margin.
FRAME_PADDING = 6
SIDE_MARGIN = 72 - FRAME_PADDING
TOP_MARGIN = 54 - FRAME_PADDING
BOTTOM_MARGIN = 43 - FRAME_PADDING


class DatedLine(Flowable):
    """A bold name and location on the left with dates aligned to the right margin."""

    def __init__(self, name: str, location: str, dates: str, size: float):
        super().__init__()
        self.name, self.location, self.dates, self.size = name, location, dates, size
        self.spaceBefore = 1

    def wrap(self, available_width, available_height):
        self.width = available_width
        self.height = self.size * LEADING_RATIO
        return self.width, self.height

    def draw(self):
        canvas = self.canv
        baseline = self.size * 0.25
        canvas.setFont(BOLD, self.size)
        canvas.drawString(0, baseline, self.name)
        offset = stringWidth(self.name, BOLD, self.size)
        canvas.setFont(REGULAR, self.size)
        canvas.drawString(offset, baseline, f" | {self.location}")
        canvas.drawRightString(self.width, baseline, self.dates)


def styles(size: float) -> dict[str, ParagraphStyle]:
    leading = size * LEADING_RATIO
    body = ParagraphStyle("body", fontName=REGULAR, fontSize=size, leading=leading)
    return {
        "body": body,
        "name": ParagraphStyle("name", parent=body, fontName=BOLD, fontSize=NAME_SIZE,
                               leading=NAME_SIZE * 1.2, alignment=TA_CENTER),
        "contact": ParagraphStyle("contact", parent=body, alignment=TA_CENTER),
        "heading": ParagraphStyle("heading", parent=body, fontName=BOLD, spaceBefore=7, keepWithNext=1),
        "title": ParagraphStyle("title", parent=body, fontName=ITALIC, keepWithNext=1),
        "bullet": ParagraphStyle("bullet", parent=body, leftIndent=18, bulletIndent=6.75,
                                 bulletFontName=REGULAR, bulletFontSize=size, spaceBefore=1),
        "letter": ParagraphStyle("letter", parent=body, spaceAfter=10),
    }


def header(resume: dict, style: dict) -> list:
    return [Paragraph(escape(resume["name"]), style["name"]),
            Paragraph(escape(resume["contact"]), style["contact"])]


def heading(text: str, style: dict) -> list:
    return [Paragraph(text, style["heading"]),
            HRFlowable(width="100%", thickness=1, color="black", spaceBefore=1, spaceAfter=3)]


def resume_story(resume: dict, size: float) -> list:
    style = styles(size)
    story = header(resume, style) + heading("EXPERIENCE", style)
    for job in resume["experience"]:
        story.append(DatedLine(job["company"], job["location"], job["dates"], size))
        story.append(Paragraph(escape(job["title"]), style["title"]))
        for bullet in job["bullets"]:
            text = f"<b>{escape(bullet['label'])}</b>: {escape(bullet['text'])}"
            story.append(Paragraph(text, style["bullet"], bulletText="•"))
    story += heading("TECHNICAL SKILLS", style)
    for group in resume["skills"]:
        items = escape(", ".join(group["items"]))
        story.append(Paragraph(f"<b>{escape(group['label'])}:</b> {items}", style["body"]))
    story += heading("EDUCATION", style)
    education = resume["education"]
    story.append(DatedLine(education["school"], education["location"], education["dates"], size))
    story.append(Paragraph(escape(education["degree"]), style["title"]))
    return story


def build(story: list, title: str, author: str) -> tuple[bytes, int]:
    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=LETTER, leftMargin=SIDE_MARGIN, rightMargin=SIDE_MARGIN,
                            topMargin=TOP_MARGIN, bottomMargin=BOTTOM_MARGIN, title=title, author=author)
    doc.build(story)
    return buffer.getvalue(), doc.page


def render(resume: dict, path: Path) -> int:
    """Writes the resume and returns its page count."""
    author = resume["name"].title()
    for size in FONT_SIZES:
        data, pages = build(resume_story(resume, size), f"{author} Resume", author)
        if pages == 1:
            break
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return pages


def render_cover_letter(resume: dict, company: str, paragraphs: list[str], path: Path) -> int:
    """Writes the cover letter and returns its page count."""
    style = styles(FONT_SIZES[0])
    author = resume["name"].title()
    story = header(resume, style) + [Spacer(1, 18)]
    story.append(Paragraph(f"{date.today():%B} {date.today().day}, {date.today().year}", style["letter"]))
    story.append(Paragraph(f"Dear {escape(company)} Hiring Team,", style["letter"]))
    story += [Paragraph(escape(text), style["letter"]) for text in paragraphs]
    story.append(Paragraph("Best,", style["letter"]))
    story.append(Paragraph(escape(author), style["body"]))
    data, pages = build(story, f"{author} Cover Letter", author)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return pages
