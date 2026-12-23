"""Small single-line vector alphabet for drawing legible labels on a canvas.

Coordinates use a 10 x 14 em grid. Lowercase input is rendered in a clean
uppercase drafting style so spacing is deterministic and letters stay on one row.
"""
from __future__ import annotations

FONT: dict[str, tuple[tuple[tuple[int, int], ...], ...]] = {
    "A": (((0, 14), (0, 4), (5, 0), (10, 4), (10, 14)), ((0, 8), (10, 8))),
    "B": (((0, 0), (0, 14)), ((0, 0), (7, 0), (10, 3), (9, 6), (7, 7), (0, 7)),
          ((0, 7), (7, 7), (10, 9), (10, 12), (7, 14), (0, 14))),
    "C": (((10, 1), (4, 0), (1, 3), (0, 6), (0, 11), (3, 14), (10, 13)),),
    "D": (((0, 0), (0, 14), (5, 14), (9, 11), (10, 7), (9, 3), (5, 0), (0, 0)),),
    "E": (((0, 0), (0, 14), (10, 14)), ((0, 7), (8, 7)), ((0, 0), (10, 0))),
    "F": (((0, 14), (0, 0), (10, 0)), ((0, 7), (8, 7))),
    "G": (((10, 2), (6, 0), (2, 1), (0, 5), (0, 10), (2, 13), (6, 14), (10, 12), (10, 8), (6, 8)),),
    "H": (((0, 0), (0, 14)), ((10, 0), (10, 14)), ((0, 7), (10, 7))),
    "I": (((2, 0), (8, 0)), ((5, 0), (5, 14)), ((2, 14), (8, 14))),
    "J": (((2, 0), (10, 0), (10, 10), (7, 14), (3, 14), (0, 11)),),
    "K": (((0, 0), (0, 14)), ((10, 0), (0, 7), (10, 14))),
    "L": (((0, 0), (0, 14), (10, 14)),),
    "M": (((0, 14), (0, 0), (5, 7), (10, 0), (10, 14)),),
    "N": (((0, 14), (0, 0), (10, 14), (10, 0)),),
    "O": (((3, 0), (7, 0), (10, 3), (10, 11), (7, 14), (3, 14), (0, 11), (0, 3), (3, 0)),),
    "P": (((0, 14), (0, 0), (7, 0), (10, 3), (10, 5), (7, 8), (0, 8)),),
    "Q": (((3, 0), (7, 0), (10, 3), (10, 11), (7, 14), (3, 14), (0, 11), (0, 3), (3, 0)),
          ((6, 10), (10, 14))),
    "R": (((0, 14), (0, 0), (7, 0), (10, 3), (10, 5), (7, 8), (0, 8)), ((6, 8), (10, 14))),
    "S": (((10, 1), (7, 0), (3, 0), (0, 3), (1, 6), (8, 8), (10, 10), (9, 13), (6, 14), (2, 14), (0, 12)),),
    "T": (((0, 0), (10, 0)), ((5, 0), (5, 14))),
    "U": (((0, 0), (0, 10), (3, 14), (7, 14), (10, 10), (10, 0)),),
    "V": (((0, 0), (5, 14), (10, 0)),),
    "W": (((0, 0), (2, 14), (5, 8), (8, 14), (10, 0)),),
    "X": (((0, 0), (10, 14)), ((10, 0), (0, 14))),
    "Y": (((0, 0), (5, 7), (10, 0)), ((5, 7), (5, 14))),
    "Z": (((0, 0), (10, 0), (0, 14), (10, 14)),),
    "0": (((3, 0), (7, 0), (10, 3), (10, 11), (7, 14), (3, 14), (0, 11), (0, 3), (3, 0)),),
    "1": (((2, 3), (5, 0), (5, 14)), ((2, 14), (8, 14))),
    "2": (((0, 3), (3, 0), (7, 0), (10, 3), (10, 5), (0, 14), (10, 14)),),
    "3": (((0, 1), (7, 0), (10, 3), (8, 7), (5, 7)), ((8, 7), (10, 10), (9, 13), (6, 14), (0, 13))),
    "4": (((8, 14), (8, 0), (0, 9), (10, 9)),),
    "5": (((10, 0), (1, 0), (1, 6), (7, 6), (10, 9), (9, 13), (6, 14), (1, 13)),),
    "6": (((9, 0), (3, 1), (0, 6), (0, 11), (3, 14), (7, 14), (10, 11), (10, 9), (7, 7), (0, 7)),),
    "7": (((0, 0), (10, 0), (3, 14)),),
    "8": (((3, 7), (0, 4), (1, 1), (5, 0), (9, 1), (10, 4), (7, 7), (3, 7), (0, 10), (1, 13), (5, 14), (9, 13), (10, 10), (7, 7)),),
    "9": (((10, 7), (3, 7), (0, 4), (1, 1), (5, 0), (9, 1), (10, 4), (10, 9), (7, 13), (1, 14)),),
    "-": (((1, 7), (9, 7)),),
    ".": (((5, 13), (5, 14)),),
    "!": (((5, 0), (5, 10)), ((5, 13), (5, 14))),
    "?": (((0, 3), (3, 0), (7, 0), (10, 3), (9, 6), (5, 8), (5, 10)), ((5, 13), (5, 14))),
}


def layout_text(text: str, x: int, y: int, height: int = 36) -> list[list[tuple[int, int]]]:
    """Return left-to-right normalized strokes for printable Latin text."""
    raw = str(text or "")
    if not raw.strip():
        raise ValueError("Text cannot be empty.")
    if not (0 <= int(x) <= 1000 and 0 <= int(y) <= 1000):
        raise ValueError("Text origin must be inside the 0..1000 frame.")
    if not (12 <= int(height) <= 120):
        raise ValueError("Text height must be between 12 and 120 frame units.")
    scale = float(height) / 14.0
    cursor = float(x)
    strokes: list[list[tuple[int, int]]] = []
    unsupported: list[str] = []
    for char in raw.upper():
        if char.isspace():
            cursor += 8.0 * scale
            continue
        glyph = FONT.get(char)
        if glyph is None:
            unsupported.append(char)
            cursor += 13.0 * scale
            continue
        for stroke in glyph:
            points = [(int(round(cursor + px * scale)), int(round(y + py * scale))) for px, py in stroke]
            if len(points) >= 2:
                strokes.append(points)
        cursor += 13.0 * scale
    if unsupported:
        symbols = "".join(sorted(set(unsupported)))
        raise ValueError(f"Unsupported glyph(s): {symbols}. Use Latin A-Z, digits, space, and - . ! ?.")
    if cursor > 1000 or any(px < 0 or py < 0 or px > 1000 or py > 1000
                             for stroke in strokes for px, py in stroke):
        raise ValueError("Text would run outside the visible frame; reduce height or move the start point.")
    if len(strokes) > 160:
        raise ValueError("Text is too long for one drawing operation; split it into shorter words.")
    return strokes
