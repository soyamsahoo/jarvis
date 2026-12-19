"""actions/projector.py — "put it on the projector."

A report read aloud is a paragraph; a report on the stage is a document. This
action hands the text, or a picture on disk, to the visual surface through the
thread-safe `player.show_projector()` and returns one short line for the model
to say. The stage is an addition to the content panel, so nothing that used to
land there stops working.
"""
from __future__ import annotations

import os

MAX_TEXT = 24000
MAX_TITLE = 80


def _clean(value, limit: int) -> str:
    return str(value or "").replace("\r\n", "\n").strip()[:limit]


def shape(parameters: dict) -> tuple[str, str, str]:
    """(title, text, image) from a tool call, bounded and type-safe.

    Every field can be missing or the wrong type — the model fills these in and
    nothing validates them before they arrive.
    """
    p = parameters if isinstance(parameters, dict) else {}
    title = _clean(p.get("title"), MAX_TITLE) or "PROJECTION"
    text = _clean(p.get("text") or p.get("content"), MAX_TEXT)
    image = _clean(p.get("image") or p.get("path"), 512)
    return title, text, image


def describe(title: str, text: str, image: str) -> str:
    """One spoken line. Short enough that it does not compete with the screen."""
    if image:
        extra = " — the note is underneath" if text else ""
        return f"{title} is on the projector{extra}."
    words = len(text.split())
    if words > 40:
        return f"{title} is on the projector — {words:,} words."
    return f"{title} is on the projector."


def show_projector(parameters: dict, player=None) -> str:
    """Put a document or a picture on the stage. Never raises, never blocks."""
    try:
        title, text, image = shape(parameters)
        if not text and not image:
            return ("There is nothing to project yet — give me the text or the "
                    "path to a picture first.")

        note = ""
        if image:
            try:
                exists = os.path.isfile(image)
            except (OSError, ValueError):
                exists = False
            if not exists:
                note = " I could not find that picture, so the text is up instead."
                image = ""
                if not text:
                    return ("I could not find that picture and there is no text "
                            "to show, so the projector is empty.")

        stage = getattr(player, "show_projector", None) if player is not None else None
        if callable(stage):
            try:
                stage(title, text, image)
                return describe(title, text, image) + note
            except Exception as e:
                print(f"[Projector] stage refused the request: {e}")

        # A UI without the stage still has the panel; a document that cannot be
        # projected should still be readable.
        board = getattr(player, "show_content", None) if player is not None else None
        if callable(board):
            try:
                board(title, text or f"[picture] {image}")
                return f"{title} is on the board." + note
            except Exception as e:
                print(f"[Projector] content panel refused the request: {e}")

        return ("The projection stage is not attached to this session, so I "
                "cannot show it." + note)
    except Exception as e:
        return f"I could not put that on the projector: {e}"


TOOL = {
    "name": "show_projector",
    "description": (
        "Put a document, a report or a picture on the large projection stage. "
        "Use it when the user asks to project something, put it on the big "
        "screen, 'show me that properly', or when a result is long enough that "
        "reading it aloud is the wrong shape — a full report, a document, a "
        "table, a screenshot or an image file. Pass the finished text in "
        "`text` and/or a local image path in `image`. The content panel remains "
        "the place for short answers, so do not project every tool result."
    ),
    "tier": "core",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "title": {
                "type": "STRING",
                "description": "A short heading for the plate, e.g. the report's name.",
            },
            "text": {
                "type": "STRING",
                "description": (
                    "The body to project, as plain text with real line breaks. "
                    "Keep it under about 20,000 characters."
                ),
            },
            "image": {
                "type": "STRING",
                "description": (
                    "Optional absolute path to a local picture (.png, .jpg, "
                    ".jpeg, .webp, .bmp or .gif). When given, the picture is "
                    "what gets projected."
                ),
            },
        },
        "required": [],
    },
    "handler": show_projector,
}
