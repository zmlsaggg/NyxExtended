"""Facts about a page that a model working from names and one frame a second keeps missing.

12-23 long tasks: five settings were changed over four sections and only the last was saved, because each section had its own
Save button; and a form that empties itself after sending read as "it did not work", so one person was added four times.
"""
from __future__ import annotations

import os
import re
from typing import Any, Sequence

_SAVE = re.compile(r"(?:save(?: (?:all )?(?:changes|settings|preferences))?|apply(?: changes| settings)?|"
                   r"update (?:settings|preferences|profile))", re.I)
_SENDS = re.compile(r"\b(?:place order|order|buy|pay|book|send|submit|add|create|post|continue|next|confirm|search|sign|log)\b", re.I)
_NOT_ASKED = re.compile(r"\b(?:don'?t|do not|without|never|no need to|before you)\b[^.;]{0,25}\b(?:sav|submit|apply)", re.I)
_STATE = re.compile(r"(.+?) (?:\((on)\)|\[(x| )\])$")
_FIELD = re.compile(r'(.+?) = "(.*?)"')


def save_button(listing: Any) -> str:
    """The page's own Save button, by name, or ''."""
    if not isinstance(listing, str):
        return ""
    for name in re.findall(r"Btn:([^,|]+)", listing):
        if _SAVE.fullmatch(name.strip()):
            return name.strip()
    return ""


def _switches(text: Sequence[str]) -> set[str]:
    """Names of the switches and boxes that are on."""
    out = set()
    for t in text:
        m = _STATE.match(str(t).strip())
        if m and (m[2] or m[3] == "x"):
            out.add(m[1])
    return out


def _pressed(actions: Sequence[Any], kinds: tuple[str, ...]) -> list[str]:
    return [a.target_label.split(":", 1)[1].strip() for a in actions
            if a.op == "click" and (a.target_label or "").startswith(kinds)]


class SaveWatch:
    """What was changed on this page and not saved yet."""

    def __init__(self) -> None:
        self.changed: list[str] = []
        self.button = ""
        self.told = False
        self.held: tuple = ()

    def after(self, goal: str, actions: Sequence[Any], picked: str, before: Sequence[str], now: Sequence[str],
              listing: Any, listing_before: Any = None) -> dict[str, str]:
        """Notes for the result of one act. A Save that only turned up with this act is not the page's own
        (12-23: Chrome's "save this address?" bubble after a checkout)."""
        if listing_before is not None and any(_SENDS.search(n) for n in _pressed(actions, ("Btn:",))):
            self.__init__()                      # the form was sent; there is nothing left to save
            return {}
        if listing_before is not None and not save_button(listing_before):
            return {}
        if os.environ.get("SLIP_SAVE_NOTE", "1") == "0" or _NOT_ASKED.search(goal or ""):
            return {}
        saved = any(_SAVE.fullmatch(n) for n in _pressed(actions, ("Btn:",)))
        clicked = {n.lower() for n in _pressed(actions, ("Btn:", "Chk:", "Rad:"))}
        moved = bool(_pressed(actions, ("Link:", "Tab:", "Item:")))
        if moved and self.button and not saved:         # flipped a switch and opened the next section in one go
            self._add(n for n in _switches(before) if n.lower() in clicked)
        gone = moved and self.changed and not saved
        names = {m[1] for t in now for m in [_FIELD.match(str(t))] if m} | {str(t).split(" (")[0].split(" [")[0] for t in now}
        if gone and not any(c in names for c in self.changed):
            lost, button = ", ".join(self.changed), self.button
            self.__init__()
            self.button = save_button(listing)
            return {"left_without_saving": f"You changed {lost} and opened another page without pressing '{button}', so that change "
                                           f"was probably lost. Go back, look, set it again if needed and press '{button}' there. "
                                           "Each section is saved on its own."}
        if saved:
            self.__init__()
            return {}
        button = self.button = save_button(listing)
        if not button:
            return {}
        if picked:
            self._add(m.strip() for m in re.findall(r'(?:^|; )([^=;]+?) = "', picked))
        self._add(n for n in _switches(before) ^ _switches(now) if n.lower() in clicked)
        if not self.changed:
            return {}
        if self.told:
            return {}
        self.told = True
        return {"needs_saving": f"This page has a '{button}' button. Press it before you open another section or finish, "
                                "or the change is lost."}

    def stop_at(self, goal: str, actions: Sequence[Any], listing: Any, picked: str = "") -> tuple[int, str]:
        """(how many of these steps to run, why) when they change something and then follow a link away from a page
        whose Save button was not pressed. (len, "") = run them all. Said once per set of changes."""
        n, button = len(actions), save_button(listing)
        if os.environ.get("SLIP_SAVE_NOTE", "1") == "0" or not button or _NOT_ASKED.search(goal or ""):
            return n, ""
        open_, box = list(self.changed), ""
        open_ += [m.strip() for m in re.findall(r'(?:^|; )([^=;]+?) = "', picked or "") if m.strip() not in open_]
        for i, a in enumerate(actions):
            label = (a.target_label or "").strip()
            name = label.split(":", 1)[-1].strip()
            if a.op == "click" and label.startswith("Btn:"):
                if _SAVE.fullmatch(name):
                    open_ = []
                elif not _SENDS.search(name) and not _NOT_A_FORM.search(name):
                    open_.append(name)
            elif a.op == "click" and label.startswith(("Chk:", "Rad:")):
                open_.append(name)
            elif a.op == "click" and label.startswith("Cmb:"):
                box = name
            elif box and (a.op in ("key", "type") or label.startswith("Item:")):
                open_.append(box)
                box = ""
            elif a.op == "click" and label.startswith("Link:") and open_:
                key = tuple(dict.fromkeys(open_))
                if key == self.held:
                    return n, ""
                self.held = key
                return i, (f"Stopped before '{name}': {', '.join(key)} was changed and '{button}' has not been pressed, so leaving this "
                           f"page would lose it. Press '{button}' first, then open '{name}'.")
        return n, ""

    def _add(self, names) -> None:
        self.changed += [n for n in names if n not in self.changed]

    def at_done(self) -> str:
        """Why this is not finished yet, once."""
        if not self.changed or not self.button:
            return ""
        why = f"{', '.join(self.changed)} was changed but '{self.button}' has not been pressed, so it is not saved. Press it, then call done."
        self.__init__()
        return why


_AGAIN = re.compile(r"\b(?:again|twice|copies|duplicates?|times|identical|the same)\b", re.I)
_FAILED = re.compile(r"\b(?:error|failed|failure|invalid|try again|could not|couldn't|not sent|required)\b", re.I)


def _words(t: str) -> list[str]:
    return re.findall(r"[a-z]{4,}", t.lower())


_NOT_A_FORM = re.compile(r"\b(?:search|find|filter|go|sign in|log ?in|next|previous|back|cancel|close|undo|bold|italic)\b", re.I)
_CHOICE = re.compile(r'(.+?) = "(.*?)" \(dropdown')
_CHOSEN = re.compile(r"(.+?) \(selected\)$")


class Forms:
    """What is being filled in on this page, over one or several acts."""

    def __init__(self) -> None:
        self.field = ""
        self.filled: dict[str, str] = {}
        self.picked: set[str] = set()
        self.sent: dict[tuple, int] = {}
        self.opened: dict[str, str] = {}         # fields clicked in this form: lower case -> as named
        self.asked: set[tuple] = set()

    def _walk(self, actions: Sequence[Any], done: bool) -> tuple | None:
        """The form these acts would send: (what it says, button). done: they ran, so remember them."""
        field, filled, picked, key = self.field, dict(self.filled), set(self.picked), None
        for a in actions:
            label = (a.target_label or "").strip()
            if a.op == "click" and label.startswith(("Edit:", "Doc:")):
                field = label.split(":", 1)[1].strip().lower()
            elif a.op == "click" and label.startswith(("Cmb:", "Rad:")):
                field = ""
                picked.add(label[4:].strip().lower())
            elif a.op == "type" and field and (a.text or "").strip():
                filled[field] = " ".join(a.text.split()).lower()
            elif a.op == "click" and label.startswith("Btn:"):
                if filled and not _NOT_A_FORM.search(label[4:]):
                    key = (tuple(sorted(filled.items())), label[4:].strip().lower())
        if done:
            self.field, self.filled, self.picked = field, filled, picked
        return key

    def ran(self, actions: Sequence[Any], emptied: bool, appeared: Sequence[str]) -> None:
        """After an act. emptied: the page cleared the fields, so the form went out."""
        key = self._walk(actions, True)
        for a in actions:
            label = (a.target_label or "").strip()
            if a.op == "click" and label.startswith("Edit:") and "search" not in label.lower():
                self.opened[label[5:].strip().lower()] = label[5:].strip()
        if key:
            self.opened = {}
        if emptied:
            if key and not any(_FAILED.search(str(t)) for t in appeared):
                self.sent.setdefault(key, 0)
            self.filled, self.picked = {}, set()

    def would_send(self, actions: Sequence[Any]) -> list[str]:
        """The values in the form these acts sent."""
        key = self._walk(actions, False)
        return [v for _, v in key[0]] if key else []

    def note_pick(self, picked: str) -> None:
        self.picked |= {m.strip().lower() for m in re.findall(r'(?:^|; )([^=;]+?) = "', picked or "")}

    def refuse(self, goal: str, actions: Sequence[Any]) -> str:
        """The same filled form is not sent twice (told 'it was sent', the model still sent it three more times)."""
        key = self._walk(actions, False)
        if os.environ.get("SLIP_FORM_TWICE", "1") == "0" or key not in self.sent or _AGAIN.search(goal or ""):
            return ""
        self.sent[key] += 1
        if self.sent[key] > 3:                  # it insists: maybe it knows something the page does not say
            return ""
        what = ", ".join(v for _, v in key[0])[:120]
        return (f"Not sent again: this exact form ({what}) already went out with '{key[1]}', and the page emptied it to take the "
                "next one. That part is DONE. Do the next part of the goal, or call done if nothing is left.")

    def untouched(self, actions: Sequence[Any], now: Sequence[str], listing: Any = "", read: str = "", goal: str = "") -> str:
        """Before a form of two or more fields goes out for the first time: choices nobody made that what was read
        speaks against. 12-23: an order went by standard delivery though the mail said express; a customer was filed
        under Brazil, which nothing mentioned. read: everything seen so far, lower case."""
        if os.environ.get("SLIP_FORM_CHOICES", "1") == "0" or not actions or actions[-1].op != "click":
            return ""
        key = self._walk(actions, False)
        last = (actions[-1].target_label or "")
        blank = {m[1].strip().lower() for t in now for m in [_FIELD.match(str(t))] if m and not m[2].strip()}
        typed = {f for f, _ in key[0]} if key else set()
        forgot = [name for low, name in self.opened.items() if low in blank and low not in typed]
        if key and forgot and last[4:].strip().lower() == key[1] and ("blank", key[1]) not in self.asked:
            self.asked.add(("blank", key[1]))
            return (f"NOT sent yet: you opened {', '.join(forgot)} but nothing was typed there, it is still empty. Fill it in, then "
                    f"press '{key[1]}'. If it should stay empty, press '{key[1]}'.")
        if not key or len(key[0]) < 2 or last[4:].strip().lower() != key[1] or (key[1], key[0]) in self.asked:
            return ""
        form = (key[1], key[0])
        touched = {t.lower() for t in self.picked} | {(a.target_label or "")[4:].strip().lower() for a in actions
                                                      if (a.target_label or "").startswith(("Cmb:", "Rad:"))}
        known = f"{goal.lower()} . {read}"
        for t in now:                                # what this very page says is no evidence
            known = known.replace(str(t).lower(), " ")
        left = []
        for m in (m for t in now for m in [_CHOICE.match(str(t))] if m):
            value = re.compile(rf"\b{re.escape(m[2].strip().lower())}")
            if m[1].strip().lower() in touched:
                continue
            if not value.search(known):
                left.append(f'{m[1]} is still "{m[2]}", which neither the goal nor anything you read mentions')
                continue
            # "Brazil" may be all over the customer list and still be wrong for the person being filed.
            about = [known[h.start():h.end() + 110] for _, v in key[0] if len(v) >= 6
                     for h in re.finditer(re.escape(v), known)]
            if about and not any(value.search(a) for a in about):
                left.append(f'{m[1]} is still "{m[2]}", but what you read about this one was "...{" ".join(max(about, key=len).split())[:220]}..."')
        chosen = [m[1].strip() for t in now for m in [_CHOSEN.match(str(t).strip())] if m]
        if chosen and not any(c.lower() in touched for c in chosen) and isinstance(listing, str):
            have = _words(" ".join(chosen))
            for other in re.findall(r"Rad:([^,|]+)", listing):
                for w in () if other.strip() in chosen else [w for w in _words(other)[:1] if w not in have]:
                    hit = re.search(rf"\b{re.escape(w)}\b", known)
                    if hit:
                        said = " ".join(known[max(0, hit.start() - 50):hit.end() + 50].split())
                        left.append(f"'{chosen[0]}' is chosen, but you read \"...{said}...\", which points to '{other.strip()}'")
                        break
        if not left:
            return ""
        self.asked.add(form)
        return (f"Filled in but NOT sent yet. The page chose these, not you: {'; '.join(left[:5])}. Set what is wrong (click it by name), "
                f"then press '{key[1]}'. If it is right as it is, press '{key[1]}'.")


def parts_sent(checklist: Sequence[dict], values: Sequence[str]) -> list[dict]:
    """Open parts of the plan that name what was just sent ('Add Marta Rios'). The model often forgets to tick
    them, done is refused for it, and it does them again."""
    return [c for c in checklist if c.get("state") != "done" and any(
        len(v) >= 5 and re.search(rf"\b{re.escape(v)}\b", str(c.get("part", "")).lower()) for v in values)]


_ALL = re.compile(r"\b(?:every|all|each|how many|everyone|everybody|any|whichever|total)\b", re.I)
_PAGE = re.compile(r"\bpage (\d+) of (\d+)\b", re.I)


class Pages:
    """Which pages of a list were looked at, for a request about all of it."""

    def __init__(self) -> None:
        self.seen: dict[int, set[int]] = {}
        self.told = False

    def look(self, now: Sequence[str]) -> None:
        for t in now:
            m = _PAGE.search(str(t))
            if m and 1 < int(m[2]) <= 40:
                self.seen.setdefault(int(m[2]), set()).add(int(m[1]))

    def missing(self, goal: str) -> str:
        if self.told or os.environ.get("SLIP_LIST_PAGES", "1") == "0" or not _ALL.search(goal or "") or not self.seen:
            return ""
        total, seen = list(self.seen.items())[-1]
        left = [n for n in range(1, total + 1) if n not in seen]
        if not left:
            return ""
        self.told = True
        return (f"The list has {total} pages and you have not looked at page {', '.join(map(str, left[:8]))}. The request is about all of "
                "it: open the rest (Next), do or count what is there, then call done.")


def form_sent(actions: Sequence[Any], sent: set[str], now: Sequence[str]) -> str:
    """The fields just typed into are empty again after the button: the form went out."""
    if os.environ.get("SLIP_FORM_SENT", "1") == "0" or not sent:
        return ""
    empty = {m[1].strip().lower() for t in now for m in [_FIELD.match(str(t))] if m and not m[2].strip()}
    buttons = _pressed(actions, ("Btn:",))
    if not sent <= empty or not buttons:
        return ""
    return (f"The form emptied itself after '{buttons[-1]}', which means it was sent, once. Empty fields are not a failure here: "
            "do not send the same thing again. Go on with the next part.")
