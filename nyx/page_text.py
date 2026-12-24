"""Put what a window shows into the order a person reads it.

12-23 long tasks: a shop shows three products side by side. Read as lines across the screen that was "name, name, name,
price, price, price", and the model named the wrong product for a price. Cards are read one at a time, table rows as rows.
"""
from __future__ import annotations

import re
from statistics import median

CELL = 50029


def _shape(t: str) -> str:
    if re.search(r"[$£€]\s?\d", t):
        return "money"
    if re.fullmatch(r"[\d.,:%+\-/ ]+", t):
        return "number"
    return "count" if re.match(r"\d", t) else "text"


def _lines(items: list[tuple]) -> list[list[tuple]]:
    out: list[list[tuple]] = []
    for it in sorted(items, key=lambda x: (x[0], x[1])):
        if out and it[0] - out[-1][0][0] <= 8:
            out[-1].append(it)
        else:
            out.append([it])
    for line in out:
        line.sort(key=lambda x: x[1])
    return out


def _once(line: list[tuple]) -> list[tuple]:
    """A cell and the text inside it carry the same words: keep one."""
    kept: list[tuple] = []
    for it in line:
        if not any(k[4] == it[4] and it[1] < k[3] + 4 and k[1] < it[3] + 4 for k in kept):
            kept.append(it)
    return kept


def _with_title(it: tuple, links: list[tuple]) -> str:
    """'— P. Novak · $16.50' right behind a link is about that link: 'Salt Roads — P. Novak · $16.50' (12-24)."""
    if len(re.findall(r"[^\W_]", it[4])) >= 3 and it[5] not in (50003, 50004):
        for k in links:
            if -2 <= it[1] - k[3] <= 14 and min(k[2], it[2]) - max(k[0], it[0]) > .5 * min(k[2] - k[0], it[2] - it[0]) and k[4] not in it[4]:
                return f"{k[4]} {it[4]}"
    return it[4]


def _is_grid(band: list[list[tuple]], cols: list[int]) -> bool:
    """Cards put like beside like (three prices in a line); a list of rows puts like under like."""
    across = [len({_shape(i[4]) for i in line}) == 1 for line in band]
    down = []
    for c in cols:
        shapes = [_shape(i[4]) for line in band for i in line if abs(i[1] - c) <= 12]
        down.append(len(set(shapes)) == 1)
    return sum(across) / len(across) > sum(down) / len(down)


def read(items: list[tuple], links: list[tuple] = ()) -> list[str]:
    """items: (top, left, bottom, right, words, control type), any order. One string per thing on the page.
    links: the same, for names that are only worth saying on a card they belong to (a product's title)."""
    lines = [_once(x) for x in _lines(items)]
    out: list[str] = []
    n = 0
    while n < len(lines):
        line = lines[n]
        if len(line) >= 2 and sum(i[5] == CELL for i in line) * 2 >= len(line):
            out.append(" | ".join(i[4] for i in line))
            n += 1
            continue
        cols = [i[1] for i in line]
        end = n + 1
        # A line may be short (the last row of cards, an item without a rating), but never start somewhere new.
        while (len(line) >= 2 and end < len(lines) and lines[end][0][0] - max(i[2] for i in lines[end - 1]) < 90
               and all(i[5] != CELL and min(abs(i[1] - c) for c in cols) <= 12 for i in lines[end])):
            end += 1
        band = lines[n:end]
        if len(band) < 2 or sum(len(x) >= 2 for x in band) < 2 or not _is_grid(band, cols):
            out += [_with_title(i, links) for i in line]
            n += 1
            continue
        gaps = [band[k + 1][0][0] - max(i[2] for i in band[k]) for k in range(len(band) - 1)]
        usual = max(median(gaps), 1)
        rows, now = [], [band[0]]
        for k, gap in enumerate(gaps):
            if gap > 1.5 * usual + 4 and len(now) > 1:
                rows.append(now)
                now = []
            now.append(band[k + 1])
        rows.append(now)
        above = band[0][0][0] - 90
        for row in rows:
            low = max(i[2] for x in row for i in x)
            for c in cols:
                card = [i for x in row for i in x if abs(i[1] - c) <= 12]
                if card:
                    card += [k for k in links if abs(k[1] - c) <= 12 and max(above, card[0][0] - 90) <= k[0] < low and k[2] - k[0] < 90]
                    out.append(" | ".join(dict.fromkeys(i[4] for i in sorted(card, key=lambda x: x[0]))))
            above = low - 4
        n = end
    return out
