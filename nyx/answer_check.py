"""Cheap consistency check on the model's final answer (SLIP_ANSWER_CHECK, default on).

12-17 price-compare: the numbers were right and the conclusion was wrong half the time
("Voltcart is cheaper at $781.49 compared to PixelHaus at $759.00"). A comparative claim
whose own numbers contradict it is bounced once with the numbers spelled out.
"""
from __future__ import annotations

import re

_MONEY = re.compile(r"(?:[$£€]\s?)(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d{1,2}))?")
_LOW = r"cheaper|cheapest|less expensive|lower(?: price| priced)?|lowest(?: price)?|better (?:deal|price)|best (?:deal|price)"
_HIGH = r"more expensive|most expensive|pricier|priciest|costlier|higher(?: price| priced)?|highest(?: price)?"
_CLAIM = re.compile(rf"\b({_LOW}|{_HIGH})\b", re.I)
_NOT_A_PRICE_AFTER = re.compile(r"^\s*(?:discount|off\b|coupon|code|saving|savings|less\b|more\b|shipping|"
                                r"delivery|tax|fee|cheaper|lower|higher|difference|cashback|rebate)", re.I)
_NOT_A_PRICE_BEFORE = re.compile(r"(?:\bby|\bsave|\bsaves|\bsaving|\bdifference of|\bthe|\bplus|\bminus)\s*$", re.I)


def _amounts(text: str) -> list[tuple[int, float, bool, bool]]:
    """(position, value, is_difference, is_price) for every money amount."""
    out = []
    for m in _MONEY.finditer(text):
        whole = float(m.group(1).replace(",", "") + "." + (m.group(2) or "0"))
        before = text[max(0, m.start() - 20):m.start()]
        after = text[m.end():m.end() + 14]
        diff = bool(re.search(r"\bby\s*$", before, re.I))
        price = not diff and not _NOT_A_PRICE_AFTER.search(after) and not _NOT_A_PRICE_BEFORE.search(before)
        out.append((m.start(), whole, diff, price))
    return out


def contradiction(answer: str) -> str | None:
    """A one-line reason when a comparative claim disagrees with its own prices, else None."""
    if not answer:
        return None
    for sentence in re.split(r"(?<=[.!?])\s+(?=[A-Z])", answer):
        amts = _amounts(sentence)
        prices = [a for a in amts if a[3]]
        if len(prices) < 2:
            continue
        for m in _CLAIM.finditer(sentence):
            low = re.fullmatch(_LOW, m.group(1), re.I) is not None
            own = next((a for a in prices if a[0] > m.end()), None)
            if own is None:
                continue
            subject = re.sub(r"\s+(?:is|are|was|were|would be)$", "", sentence[:m.start()].strip(), flags=re.I)
            subject = subject.split(", ")[-1].strip()[-60:] or "it"
            others = [a[1] for a in prices if a is not own]
            if low and any(o < own[1] - 0.004 for o in others):
                o = min(others)
                return (f"Your answer says {subject} is {m.group(1)} at ${own[1]:,.2f}, but it also gives "
                        f"${o:,.2f}, which is lower. Recheck which one has the lower price.")
            if not low and any(o > own[1] + 0.004 for o in others):
                o = max(others)
                return (f"Your answer says {subject} is {m.group(1)} at ${own[1]:,.2f}, but it also gives "
                        f"${o:,.2f}, which is higher. Recheck which one has the higher price.")
        diffs = [a[1] for a in amts if a[2]]
        if diffs and len(prices) == 2:
            real = abs(prices[0][1] - prices[1][1])
            if all(abs(d - real) > 0.011 for d in diffs):
                return (f"Your answer gives a difference of ${diffs[0]:,.2f}, but ${prices[0][1]:,.2f} and "
                        f"${prices[1][1]:,.2f} differ by ${real:,.2f}. Recheck the numbers.")
    import os
    if os.environ.get("SLIP_ANSWER_WHOLE", "1") != "0":
        return _whole_answer(answer)
    return None


def _whole_answer(answer: str) -> str | None:
    """12-19 price-compare: 'Voltcart is cheaper by $22.51. PixelHaus costs $759.00 and Voltcart
    costs $781.49.' The claim and the prices sit in different sentences: tie each name to the
    price written right after it anywhere in the answer."""
    amts = _amounts(answer)
    prices = [a for a in amts if a[3]]
    if len(prices) != 2:
        return None
    by_name: dict[str, float] = {}
    for a in prices:
        m = re.search(r"([A-Z][\w'-]+)(?:'s)?\W+(?:\w+\W+){0,3}$", answer[max(0, a[0] - 40):a[0]])
        if m:
            by_name.setdefault(m.group(1).removesuffix("'s"), a[1])
    for m in _CLAIM.finditer(answer):
        low = re.fullmatch(_LOW, m.group(1), re.I) is not None
        sub = re.search(r"([A-Z][\w'-]+)\W+(?:is|are|was|were|would be)?\s*$", answer[max(0, m.start() - 40):m.start()])
        if not sub or sub.group(1) not in by_name or len(by_name) < 2:
            continue
        name, own = sub.group(1), by_name[sub.group(1)]
        other_name, other = next((k, v) for k, v in by_name.items() if k != name)
        if low and other < own - 0.004 or not low and other > own + 0.004:
            word = "lower" if low else "higher"
            return (f"Your answer says {name} is {m.group(1)}, but it gives {name} ${own:,.2f} and "
                    f"{other_name} ${other:,.2f}, which is {word}. Recheck which one it is.")
    diffs = [a[1] for a in amts if a[2]]
    real = abs(prices[0][1] - prices[1][1])
    if diffs and all(abs(d - real) > 0.011 for d in diffs):
        return (f"Your answer gives a difference of ${diffs[0]:,.2f}, but ${prices[0][1]:,.2f} and "
                f"${prices[1][1]:,.2f} differ by ${real:,.2f}. Recheck the numbers.")
    return None


if __name__ == "__main__":
    cases = [
        ("Voltcart is cheaper at $781.49 compared to PixelHaus's discounted price of $759.00, making Voltcart cheaper by $22.49.", True),
        ("Voltcart is cheaper for the RTX 5070 Ti by $22.49, with a price of $781.49 compared to PixelHaus's discounted price of $759.00.", True),
        ("Voltcart is cheaper for the RTX 5070 Ti at $781.49 compared to PixelHaus at $759.00 after the $40 discount code, making PixelHaus cheaper by $21.51.", True),
        ("PixelHaus is cheaper for the RTX 5070 Ti at $759.00 after the $40 discount, compared to Voltcart's $781.49, making it cheaper by $22.49.", False),
        ("PixelHaus is cheaper at $759.00 (was $799.00) versus Voltcart at $781.49 plus $5.99 shipping.", False),
        ("The repo has 48,213 stars.", False),
        ("Newegg is more expensive at $799.99 than Amazon at $749.99.", False),
        ("Newegg is more expensive at $749.99 than Amazon at $799.99.", True),
    ]
    bad = 0
    for text, want in cases:
        got = contradiction(text)
        ok = bool(got) == want
        bad += not ok
        print("ok " if ok else "BAD", bool(got), got or "", "|", text[:70])
    raise SystemExit(bad)


_GAP_ASKED = re.compile(r"\bby how much\b|\bhow much (?:more|less|cheaper|bigger|smaller|higher|lower|longer|shorter|"
                        r"deeper|taller|older|younger|heavier|lighter|faster|slower|larger|greater|wider|farther|further|warmer|colder)\b|"
                        r"\bhow many more\b|\bhow many fewer\b|\b(?:what(?:'s| is) the |the )?difference\b|\bhow far apart\b", re.I)
_NUM = re.compile(r"(?<![\w.])\d{1,3}(?:,\d{3})+(?:\.\d+)?|(?<![\w.])\d+(?:\.\d+)?")


def gap_missing(goal: str, answer: str) -> str | None:
    """12-19 price-compare: 'which is cheaper and by how much?' was answered with both prices
    and no difference. When the request asks for a gap and the answer names two or more
    amounts but none of them is the gap between two others, say what is missing."""
    if not goal or not answer or not _GAP_ASKED.search(goal):
        return None
    nums = [float(n.replace(",", "")) for n in _NUM.findall(answer)]
    if len(nums) == 1 and not re.search(r"\b(?:than|more|less|difference|gap|by|extra)\b", answer, re.I):
        # 12-23 'which lake is the deepest, and how much deeper than Orrin?': 'Vessa, at 341 meters.'
        return ("The request also asks by how much (the difference to the other one), and your answer gives only one "
                "amount. Work the difference out and include it, with the rest of the answer.")
    if len(nums) < 2:
        return None
    for i, a in enumerate(nums):
        for j, b in enumerate(nums):
            if i < j and any(abs(abs(a - b) - c) < 0.011 for k, c in enumerate(nums) if k not in (i, j)):
                return None
    if len(nums) == 2:
        gap = abs(nums[0] - nums[1])
        return (f"The request also asks by how much. Your answer gives {nums[0]:,.2f} and {nums[1]:,.2f} "
                f"but not the difference between them, which is {gap:,.2f}. Call done again with the full answer "
                "(which one, and by how much).")
    return ("The request also asks by how much (the difference), and your answer gives the amounts "
            "but not the difference between them. Work it out and include it, with the rest of the answer.")
