"""Buttons with the same name on every row ('Reserve', 'Details', 'Delete') told apart by what stands on their row or card:
'Reserve (Balcony)'. Without this a list names only the first of them, and the others cannot be chosen."""
from __future__ import annotations

import re
from collections import defaultdict

Rect = tuple[float, float, float, float]                    # left, top, right, bottom
PLAIN = re.compile(r"[\W\d]*$|^(?:in stock|out of stock|new|sale)$", re.I)
MOST = 28


def _words(t: str) -> str:
    t = " ".join(str(t).replace(",", " ").replace("(", " ").replace(")", " ").replace("\u2026", " ").split())
    return t if len(t) <= MOST else t[:MOST].rsplit(" ", 1)[0]           # no dots: those mean "something is missing here"


MADE: set[str] = set()                                      # names made here, so that shortening keeps their end


OWN = {"close", "minimize", "maximize", "restore"}           # the window's own buttons
BAR = 60                                                    # how far down the title bar and the tabs reach


def for_window(cands: tuple, top: float | None = None) -> tuple:
    """The same for what Nyx read from a window. Commas go too: names travel as a list with commas between them.
    top: where the window begins. Its own Close keeps its plain name, because the guards that keep the window open know it by
    that (12-24: as 'Close (no. 1)' it got past them and the browser was shut); a Close on the page becomes 'Close (page)'."""
    import dataclasses
    plain = [" ".join(c.label.replace(",", " ").split()) for c in cands]
    own = {i for i, c in enumerate(cands) if top is not None and plain[i].casefold() in OWN and c.bounds[1] - top < BAR}
    press = [i for i, c in enumerate(cands) if str(c.control_type) in PRESS and c.enabled and plain[i] and i not in own]
    says = [(plain[i], c.bounds) for i, c in enumerate(cands) if str(c.control_type) in TEXTS and plain[i]]
    new = tell_apart([(f"{cands[i].control_type}:{plain[i]}", cands[i].bounds) for i in press], says)
    for i, name in zip(press, new):
        name = name.split(":", 1)[1]
        if name != plain[i]:
            MADE.add(name)
            plain[i] = name
    taken = {plain[i].casefold() for i in own}
    for i in press:
        if plain[i].casefold() in taken:
            plain[i] = f"{plain[i]} (page)"
            MADE.add(plain[i])
    return tuple(c if p == c.label else dataclasses.replace(c, label=p) for c, p in zip(cands, plain))


PRESS = {"50000", "50002", "50003", "50004", "50005", "50013"}           # button, checkbox, dropdown, field, link, radio
TEXTS = {"50020", "50029", "50005", "50034", "50035"}


def tell_apart(controls: list[tuple[str, Rect]], texts: list[tuple[str, Rect]]) -> list[str]:
    """controls: ('Btn:Reserve', rect), texts: what the page says and where. Back: a name for each control, in the same order."""
    out, groups = [c[0] for c in controls], defaultdict(list)
    for i, (name, _) in enumerate(controls):
        groups[name.lower()].append(i)
    for some in groups.values():
        spots: dict[tuple, int] = {}
        for i in some:                                      # the same thing listed twice is no second button
            spots.setdefault(tuple(round(v / 4) for v in controls[i][1]), i)
        some = list(spots.values())
        if not 2 <= len(some) <= 60:
            continue
        name = controls[some[0]][0]
        bare = name.split(":", 1)[-1].strip().lower()
        # A title that stands on the page twice ('Receptionist') is not told apart by the title next to it.
        titles = {_words(c[0].split(":", 1)[-1]).lower() for c in controls if c[0].startswith(("Link:", "50005:"))} if len(bare) > 14 else set()
        said = {}
        for i in some:
            l, t, r, b = controls[i][1]
            mid = (t + b) / 2
            beside = [j for j in some if j != i and abs((controls[j][1][1] + controls[j][1][3]) / 2 - mid) < max(8, (b - t) / 2)]
            column = [controls[j][1] for j in some if j != i and j not in beside and controls[j][1][0] < r + 40 and controls[j][1][2] > l - 40]
            above = max((x[3] for x in column if x[3] <= t + 2), default=None)
            below = min((x[1] for x in column if x[1] >= b - 2), default=None)
            if beside:                                      # cards side by side: what is over the button, in its own column
                left = max((controls[j][1][2] for j in beside if controls[j][1][2] <= l + 2), default=-1e9)
                right = min((controls[j][1][0] for j in beside if controls[j][1][0] >= r - 2), default=1e9)
                wide = min([abs(controls[j][1][0] - l) for j in beside])
                lo, hi = max(left - 1e9 if left < -1e8 else l - wide * .75, left - wide * .5), min(right, l + wide)
                top = above if above is not None else t - 420
                near = [x for x in texts if x[1][1] >= top - 2 and x[1][3] <= b + 6 and x[1][0] >= lo and x[1][0] < hi and x[1][2] > lo]
            else:                                           # one under the other: from half way to the one above to half way to the one below
                gap = min([v for v in (t - above if above is not None else None, below - b if below is not None else None) if v is not None], default=60)
                near = [x for x in texts if (x[1][1] + x[1][3]) / 2 > t - max(gap, 8) / 2 - 2 and (x[1][1] + x[1][3]) / 2 < b + max(gap, 8) / 2 + 2]
            said[i] = near
        # The name of a row stands at the same place in every row; a menu beside the list or a heading above it does not.
        across, exact = defaultdict(set), defaultdict(set)
        for i, near in said.items():
            for _, x in near:
                across[round((x[0] - controls[i][1][0]) / 8)].add(i)
                exact[round((x[0] - controls[i][1][0]) / 8), round((x[1] - controls[i][1][1]) / 8)].add(i)
        need = max(2, len(some) * .7)
        for i, near in list(said.items()):
            at = lambda x: (round((x[1][0] - controls[i][1][0]) / 8), round((x[1][1] - controls[i][1][1]) / 8))
            tier = lambda x: 0 if len(exact[at(x)]) >= need else 1 if len(across[at(x)[0]]) >= need else 2
            rows = sorted(near, key=lambda x: (tier(x), round(x[1][1] / 10), x[1][0]))
            words = [w for w in dict.fromkeys(_words(x[0]) for x in rows) if len(w) > 1 and w.lower() != bare and w.lower() not in titles and "click" not in w.lower()]
            good = [w for w in words if not PLAIN.match(w)]
            said[i] = good + [w for w in words if w not in good]
        label = {i: "" for i in some}
        for depth in range(3):                              # the first words that make it the only one
            same = defaultdict(list)
            for i in some:
                same[label[i].lower()].append(i)
            for lot in same.values():
                if len(lot) > 1:
                    for i in lot:
                        if depth < len(said[i]):
                            new = said[i][depth]
                            shared = sum(depth < len(said[j]) and said[j][depth] == new for j in lot)
                            if shared < len(lot):
                                label[i] = (label[i] + " " + new).strip() if label[i] else new
        same = defaultdict(int)
        for i in some:
            same[label[i].lower()] += 1
        turn = defaultdict(int)
        for i in some:
            turn[label[i].lower()] += 1
            tail = label[i] if same[label[i].lower()] == 1 else f"{label[i]} no. {turn[label[i].lower()]}".strip()
            out[i] = f"{name} ({tail})"
    return out
