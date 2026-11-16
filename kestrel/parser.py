"""Rule-based signal parser. No AI and no network: post text in, `Signal` out.

How a post is read:

1. clean()      Lower-case the text, flatten fancy letters, drop links.
2. Direction    Find a line that says long / short / buy / sell and looks like
                part of a signal, not part of a sentence.
3. Pair         Find the trading pair closest to that line. This is what stops
                "still holding home/usdt" at the top of a post from being
                mistaken for the pair of the signal further down.
4. Fields       From the pair/direction line downward, read the values that
                follow the labels entry, tp, sl, leverage and amt.

A post is a signal when it has both a pair and a direction. Everything else
is optional and stays None when the post does not state it.

Three gaps are filled in from the rest of the post. The signal is then flagged,
so its card says so and it never auto-executes:

* No direction word, but a pair on its own line with a TP and an SL below it.
  TP above SL means long, below means short (`direction_inferred`).
* A direction with no pair near it, in a post that names exactly one pair.
  That pair is used (`pair_inferred`).
* Neither a direction word nor a pair written out, but a line that starts
  with a coin on the exchange's list, with a TP and an SL below it. The pair
  comes from the coin and the direction from TP and SL (both flags). Posts
  that say hit, profit or closed are results, not calls, and stay ignored.

A direction that comes from the word "sell" is marked too
(`direction_from_sell`). With no TP and no SL such a post may mean "close
the trade" rather than "open a short", so it never auto-executes at night.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Collection, Iterable, Iterator
from dataclasses import dataclass
from decimal import Decimal

from .models import Direction, EntryKind, Signal


@dataclass(frozen=True)
class ParseResult:
    signal: Signal | None
    reason: str = ""  # why the post is not a signal; empty when it is one


# --------------------------------------------------------------------------
# Cleaning
# --------------------------------------------------------------------------

_CHAR_FIXES = str.maketrans({
    **dict.fromkeys("‐‑‒–—―−", "-"),                                 # every kind of dash
    **dict.fromkeys("​‌‍⁠﻿️", None),  # invisible characters
})
_KEYCAP_DIGIT = re.compile(r"[0-9#*]️?⃣")   # emoji digits used as list bullets
_LINK_OR_MENTION = re.compile(r"(?:https?://|www\.|t\.me/)\S+|@[a-z_]\w*")
_HAS_TEXT = re.compile(r"[a-z0-9]")


def clean(text: str) -> list[str]:
    """Return the post as tidy lower-case lines. Lines with no letters or digits become ''."""
    text = unicodedata.normalize("NFKC", text)   # bold and full-width letters -> plain ones
    text = _KEYCAP_DIGIT.sub(" ", text)
    text = text.translate(_CHAR_FIXES).lower()
    text = _LINK_OR_MENTION.sub(" ", text)
    text = re.sub(r"(?<![\d.,])0,(?=\d)", "0.", text)                       # 0,4    -> 0.4
    text = re.sub(r"(?<![\d.,])(\d{1,3}),(\d{3})(?![\d,])", r"\1\2", text)  # 65,000 -> 65000
    return [line.strip() if _HAS_TEXT.search(line) else "" for line in text.splitlines()]


def _block_ids(lines: list[str]) -> list[int]:
    """Number the blocks of a post. A blank line starts a new block."""
    ids, current = [], 0
    for line in lines:
        if not line:
            current += 1
        ids.append(current)
    return ids


# --------------------------------------------------------------------------
# Numbers
# --------------------------------------------------------------------------

_PERCENT = re.compile(r"[\d.]+(?:\s*-\s*[\d.]+)?\s*%")          # 40%   5-10%
_CURRENCY_SUFFIX = re.compile(r"(?<=\d)\s?(?:usdt|usd)\b")      # 10usdt -> 10
# A plain number that is not glued to a letter, so "5x" and "tp1" do not count.
_NUMBER = re.compile(r"(?<![a-z\d.])(?:\d+(?:\.\d+)?|\.\d+)(?![a-z\d]|\.\d)")


def _prices(text: str) -> list[Decimal]:
    """Every positive price-like number in the text. Skips percentages and multipliers (5x)."""
    text = _CURRENCY_SUFFIX.sub(" ", _PERCENT.sub(" ", text))
    values = [Decimal(m.group()) for m in _NUMBER.finditer(text)]
    return [v for v in values if v > 0]


# --------------------------------------------------------------------------
# Direction
# --------------------------------------------------------------------------

_DIRECTION_WORDS = {
    "long": Direction.LONG, "lonng": Direction.LONG, "loong": Direction.LONG,
    "logn": Direction.LONG, "buy": Direction.LONG,
    "short": Direction.SHORT, "shortt": Direction.SHORT, "shrot": Direction.SHORT,
    "shotr": Direction.SHORT, "sell": Direction.SHORT,
}
_DIRECTION = re.compile(r"(?<![a-z])(" + "|".join(_DIRECTION_WORDS) + r")(?![a-z])")
_WORD = re.compile(r"[a-z0-9']+")

# "don't sell", "closed long": the word right before cancels the call.
_CANCELLED_BY = {"dont", "don't", "not", "no", "never", "close", "closed", "closing", "exit"}
# "long term", "sell off": the word right after makes it an ordinary phrase.
_PHRASE_WITH = {"term", "time", "run", "way", "day", "days", "week", "weeks", "ago", "off"}
_MAX_WORDS_ON_DIRECTION_LINE = 5

_LABEL = re.compile(
    r"(?<![a-z])(?<!non-)(?:"
    r"(?P<entry>entry|entries|entery|enrty|enter|buy zone)"
    r"|(?P<tp>take[ -]?profits?|targets?|tgt|tps?|t/p)"
    r"|(?P<sl>stop[ -]?loss(?:es)?|stop[ -]?lose|stop|sl|s/l)"
    r"|(?P<lev>leverage|levrage|leverge|levarage|lev)"
    r"|(?P<amt>amount|amt)"
    r")(?![a-z])"
)


def _find_directions(lines: list[str]) -> list[tuple[int, re.Match]]:
    """Each (line number, match) where a direction word is used as a trade call.

    The word must sit on a short line ("Long position") or on a line that also
    carries a label ("AKE long entry cmp tp 0.4"). That keeps ordinary
    sentences such as "it has been a long week for us traders" out.
    """
    found = []
    for number, line in enumerate(lines):
        for match in _DIRECTION.finditer(line):
            before = _WORD.findall(line[: match.start()])
            after = _WORD.findall(line[match.end():])
            if before and before[-1] in _CANCELLED_BY:
                continue
            if after and after[0] in _PHRASE_WITH:
                continue
            is_short = len(before) + 1 + len(after) <= _MAX_WORDS_ON_DIRECTION_LINE
            if is_short or _LABEL.search(line):
                found.append((number, match))
                break  # one direction per line is enough
    return found


# --------------------------------------------------------------------------
# Pair
# --------------------------------------------------------------------------

_COIN = r"[a-z0-9]{1,15}"
_QUOTE = r"(?:usdt|ustd|udst|usd)"   # usdt and the usual slips of the finger
_SPACED_PAIR = re.compile(rf"(?<![a-z0-9])({_COIN})\s+{_QUOTE}(?![a-z0-9])")    # ake usdt
_PAIR_PATTERNS = [
    re.compile(rf"(?<![a-z0-9])({_COIN})\s?[/\\\-_:|]\s?{_QUOTE}(?![a-z0-9])"),  # ake/usdt ake-usdt
    re.compile(rf"(?<![a-z0-9])({_COIN})usdt(?![a-z0-9])"),                      # akeusdt akeusdt.p
    re.compile(rf"\$({_COIN})(?![a-z0-9.])"),                                    # $ake
    _SPACED_PAIR,
]
_LEVERAGE_SHAPE = re.compile(r"\d+x|x\d+")
_BARE_COIN = re.compile(r"[a-z0-9]{2,10}")

# Ordinary words that must never be read as a bare coin name ("long NOW").
# A coin whose ticker is an everyday word (HOME, OPEN) still works when it is
# written in full: home/usdt.
_STOPWORDS = frozenset("""
a an and are as at be but by for from go going i if in is it its me my no not now of on or our so
that the this to up us we with you your
all again also any big careful check coin coins crypto dont easy enter entry entries every fam
fast free futures gem guys here high hit hold holding hot just keep long low market more move new
next only open order pair pairs play please pls position positions premium price quick ready risk
safe scalp sell short buy signal signals singal size small soon spot still strong sure swing take
target targets then time today trade trader traders trading trend use very vip wait watch
tp tps sl stop loss profit lev leverage cross isolated margin amt amount cmp mkt limit zone usdt usd
""".split())


def _to_pair(coin: str) -> str:
    return coin.upper() + "USDT"


def _pair_matches(line: str) -> Iterator[tuple[str, re.Match]]:
    """Every pair written out in full on this line, with the regex match that found it."""
    for pattern in _PAIR_PATTERNS:
        for match in pattern.finditer(line):
            coin = match.group(1).removesuffix("usdt")   # "$akeusdt" is the coin ake
            if not re.search(r"[a-z]", coin) or _LEVERAGE_SHAPE.fullmatch(coin):
                continue  # "10 usdt" and "5x usdt" are not pairs
            if pattern is _SPACED_PAIR and coin in _STOPWORDS:
                continue  # "all usdt", "in usdt"
            yield _to_pair(coin), match


def _pair_match(line: str) -> tuple[str, re.Match] | None:
    return next(_pair_matches(line), None)


def _pair_in(line: str) -> str | None:
    found = _pair_match(line)
    return found[0] if found else None


def _pairs_named(lines: list[str]) -> set[str]:
    """Every different pair written out in full anywhere in the post."""
    return {pair for line in lines for pair, _ in _pair_matches(line)}


def _is_pair_only(line: str) -> bool:
    """True when the line holds a pair and nothing else worth reading."""
    found = _pair_match(line)
    if not found:
        return False
    match = found[1]
    return not _HAS_TEXT.search(line[: match.start()] + line[match.end():])


def _bare_coin(word: str, known_symbols: Collection[str] | None) -> str | None:
    """Read a lone word such as 'ake' as a pair, if that is believable.

    A bare word is weak evidence, so it must not be an everyday word, and when
    the exchange's symbol list is available it must be on that list.
    """
    word = re.sub(r"^[^a-z0-9]+|[^a-z0-9]+$", "", word)
    if not _BARE_COIN.fullmatch(word) or not re.search(r"[a-z]", word):
        return None
    if word in _STOPWORDS or _LEVERAGE_SHAPE.fullmatch(word):
        return None
    pair = _to_pair(word)
    if known_symbols is not None and pair not in known_symbols:
        return None
    return pair


def _find_pair(
    lines: list[str],
    blocks: list[int],
    at: int,
    direction: re.Match,
    known_symbols: Collection[str] | None,
) -> tuple[str, int] | None:
    """The pair that belongs to the direction on line `at`, and the line it is on."""
    line = lines[at]

    # 1. Written out in full inside the direction's own block, nearest line
    #    first (the line above wins over the line below).
    block = [i for i in range(len(lines)) if lines[i] and blocks[i] == blocks[at]]
    for i in sorted(block, key=lambda i: (abs(i - at), i > at)):
        if pair := _pair_in(lines[i]):
            return pair, i

    # 2. A bare coin beside the direction word: "AKE long", "long AKE".
    before = line[: direction.start()].split()[-2:]
    after = line[direction.end():].split()[:3]
    for word in before[::-1] + after:
        if pair := _bare_coin(word, known_symbols):
            return pair, at

    # 3. A bare coin alone on the line directly above or below.
    for i in (at - 1, at + 1):
        if i in block:
            words = _WORD.findall(lines[i])
            if len(words) == 1 and (pair := _bare_coin(words[0], known_symbols)):
                return pair, i

    # 4. A line holding only a pair, up to three text lines away, for posts
    #    that put a blank line between the pair and the direction.
    text_lines = [i for i in range(len(lines)) if lines[i]]
    here = text_lines.index(at)
    nearby = text_lines[max(0, here - 3): here + 4]
    for i in sorted(nearby, key=lambda i: (abs(i - at), i > at)):
        if _is_pair_only(lines[i]):
            return _pair_in(lines[i]), i

    return None


# --------------------------------------------------------------------------
# Fields: entry, TP, SL, leverage, amount
# --------------------------------------------------------------------------

_MARKET_WORD = re.compile(r"(?<![a-z])(?:cmp|market|mkt|now|current|currently)(?![a-z])")
# The "1" in "TP1 0.4" or "TP 1: 0.4" is a counter, not a price.
_TP_INDEX = re.compile(r"\s?([1-9])(?![\d,]|\.\d)\s*[:.)=-]?")
_LIST_BULLET = re.compile(r"^\W*\d{1,2}\s?[):]\s*|^\W*\d{1,2}\.\s+")   # "1) 0.4"  "2. 0.5"
_LEVERAGE = re.compile(
    r"(?<![a-z\d.])(\d{1,3})\s?x(?![a-z\d])"    # 5x
    r"|(?<![a-z\d])x\s?(\d{1,3})(?![a-z\d.])"   # x5
)
_AT_PRICE = re.compile(r"\s*(?:at|@)\s*\$?(\S+)")   # "long at 0.0026"

# Words that may sit between a label and its value, or between two values.
_VALUE_WORDS = frozenset(
    "at is price zone area around near level below above and to or "
    "cmp market mkt now current currently cross isolated usdt usd x".split()
)

_Entry = tuple[EntryKind, Decimal | None, Decimal | None, Decimal | None]


def _value_text(text: str) -> str:
    """The part of the text after a label that can still belong to its value.

    Reading stops at the first ordinary word. So "0.002 before the 3 day pump"
    gives "0.002", and the "pump 3 days" after "non-stop" gives nothing.
    """
    kept = []
    for token in text.split():
        words = re.findall(r"[a-z]+", token)
        has_digit = re.search(r"\d", token)   # "0.4", "5x" and "10usdt" are never ordinary words
        if words and not has_digit and not all(word in _VALUE_WORDS for word in words):
            break
        kept.append(token)
    return " ".join(kept)


def _read_entry(value: str) -> _Entry | None:
    """Turn the text after an entry label into (kind, price, low, high)."""
    if _MARKET_WORD.search(value):
        return EntryKind.MARKET, None, None, None
    prices = _prices(value)
    if len(prices) == 1:
        return EntryKind.PRICE, prices[0], None, None
    if len(prices) >= 2:
        low, high = min(prices), max(prices)
        return EntryKind.RANGE, (low + high) / 2, low, high
    return None


def _read_leverage(value: str) -> int | None:
    match = re.search(r"(?<![\d.])(\d{1,3})(?![\d.])", value)
    if match and int(match.group(1)) >= 1:
        return int(match.group(1))
    return None


def _read_fields(lines: list[str], blocks: list[int], start: int) -> dict:
    """Read the labelled values from line `start` to the end of the post.

    The first value found for each label wins. A line may hold several labels
    ("tp 0.4 sl 0.002"): each label owns the text up to the next label.
    """
    entry: _Entry | None = None
    take_profits: list[Decimal] = []
    tp_block: int | None = None   # all TPs must come from one block of the post
    in_tp_list = False            # True while reading number lines under "Targets:"
    stop_loss: Decimal | None = None
    leverage: int | None = None
    amount: Decimal | None = None

    for i in range(start, len(lines)):
        line = lines[i]
        labels = list(_LABEL.finditer(line))

        if in_tp_list and not labels:
            is_number_line = blocks[i] == tp_block and not re.search(r"[a-z]", line)
            listed = _prices(_LIST_BULLET.sub("", line)) if is_number_line else []
            if listed:
                take_profits += listed
                continue
        in_tp_list = False

        for n, label in enumerate(labels):
            value_end = labels[n + 1].start() if n + 1 < len(labels) else len(line)
            rest_of_label = line[label.end(): value_end]
            value = _value_text(rest_of_label)
            kind = label.lastgroup

            if kind == "entry" and entry is None:
                entry = _read_entry(value)

            elif kind == "tp" and tp_block in (None, blocks[i]):
                index = _TP_INDEX.match(value)
                found = _prices(value[index.end():] if index else value)
                if not found and index:
                    found = [Decimal(index.group(1))]   # "Tp 1" means a price of 1
                if found:
                    take_profits += found
                    tp_block = blocks[i]
                elif not _HAS_TEXT.search(rest_of_label) and value_end == len(line):
                    in_tp_list, tp_block = True, blocks[i]   # "Targets:" heading

            elif kind == "sl" and stop_loss is None:
                found = _prices(value)
                stop_loss = found[0] if found else None

            elif kind == "lev" and leverage is None:
                leverage = _read_leverage(value)

            elif kind == "amt" and amount is None:
                found = _prices(value)
                amount = found[0] if found else None

    if leverage is None:   # no label: accept a loose "5x" or "x5"
        for line in lines[start:]:
            if match := _LEVERAGE.search(line):
                leverage = int(match.group(1) or match.group(2)) or None
                break

    kind, price, low, high = entry or (None, None, None, None)
    return {
        "entry_kind": kind,
        "entry_price": price,
        "entry_low": low,
        "entry_high": high,
        "take_profits": tuple(dict.fromkeys(take_profits)),   # drop repeats, keep order
        "stop_loss": stop_loss,
        "leverage": leverage,
        "amount": amount,
    }


# --------------------------------------------------------------------------
# Building the signal
# --------------------------------------------------------------------------

def _signal_at(
    lines: list[str],
    blocks: list[int],
    at: int,
    direction: re.Match,
    pair: str,
    start: int,
    pair_inferred: bool = False,
) -> Signal:
    """The signal for the direction word on line `at`, with values read from line `start` down."""
    fields = _read_fields(lines, blocks, start)

    if fields["entry_kind"] is None:   # "long at 0.0026", with no entry label
        at_price = _AT_PRICE.match(lines[at][direction.end():])
        prices = _prices(at_price.group(1)) if at_price else []
        if prices:
            fields["entry_kind"], fields["entry_price"] = EntryKind.PRICE, prices[0]

    return Signal(
        pair=pair,
        direction=_DIRECTION_WORDS[direction.group(1)],
        pair_inferred=pair_inferred,
        direction_from_sell=direction.group(1) == "sell",
        **fields,
    )


def _signal_from_levels(
    lines: list[str], blocks: list[int], pair_lines: list[tuple[int, str]], pair_inferred: bool = False
) -> Signal | None:
    """For a post with no direction word: work the direction out from TP and SL.

    `pair_lines` are the (line number, pair) the values may belong to. A TP
    and an SL must sit below one of them. A take profit above the stop loss
    can only be a long, and one below it a short.
    """
    for i, pair in reversed(pair_lines):   # try the pair line closest above the values first
        fields = _read_fields(lines, blocks, start=i)
        take_profits, stop_loss = fields["take_profits"], fields["stop_loss"]
        if not take_profits or stop_loss is None:
            continue

        if all(tp > stop_loss for tp in take_profits):
            direction = Direction.LONG
        elif all(tp < stop_loss for tp in take_profits):
            direction = Direction.SHORT
        else:
            continue   # TPs on both sides of the SL: no way to tell

        # A stated entry price must sit between the SL and the TPs.
        entry = fields["entry_price"]
        low, high = sorted((stop_loss, take_profits[0]))
        if entry is not None and not low < entry < high:
            continue

        return Signal(pair=pair, direction=direction, direction_inferred=True, pair_inferred=pair_inferred,
                      **fields)
    return None


# Words of a post about a call's result ("Tp hit", "check out your profit"), not a new call.
_RESULT_WORD = re.compile(r"(?<![a-z])(?:hits?|profits?|close|closed|closing)(?![a-z])")


def _coin_lines(lines: list[str], blocks: list[int], known_symbols: Collection[str]) -> list[tuple[int, str]]:
    """Each (line number, pair) where a line starts with a coin on the exchange's list ("Jct is showing...")
    and a TP and an SL follow it in the same block. A bare word is weak evidence: the values must be right there.
    """
    found = []
    for i, line in enumerate(lines):
        words = _WORD.findall(line)
        if not words or not (pair := _bare_coin(words[0], known_symbols)):
            continue
        end = next((j for j in range(i, len(lines)) if blocks[j] != blocks[i]), len(lines))
        fields = _read_fields(lines[:end], blocks[:end], start=i)
        if fields["take_profits"] and fields["stop_loss"] is not None:
            found.append((i, pair))
    return found


# --------------------------------------------------------------------------
# Public functions
# --------------------------------------------------------------------------

def parse_post(text: str | None, known_symbols: Collection[str] | None = None) -> ParseResult:
    """Read one post (or one manual trade caption).

    `known_symbols` is the exchange's list of pairs, e.g. {"AKEUSDT", ...}.
    It is only used to judge bare coin names ("AKE long"). A pair written in
    full ("ake/usdt") is returned even when it is not on the list, so the
    card can say "not tradable on Bitunix".
    """
    lines = clean(text or "")
    if not any(lines):
        return ParseResult(None, "empty post")

    blocks = _block_ids(lines)
    directions = _find_directions(lines)

    # 1. The normal case: a direction word with a pair close to it.
    for at, match in directions:
        if found := _find_pair(lines, blocks, at, match, known_symbols):
            pair, pair_line = found
            return ParseResult(_signal_at(lines, blocks, at, match, pair, start=min(at, pair_line)))

    # 2. A direction word, but the pair is somewhere else in the post, as in
    #    "Eth/usdt previous hit Sl ..." followed later by "Long position".
    #    Accepted only when the post names exactly one pair. Values are read
    #    from the direction line down, not from the sentence around the pair.
    if directions:
        named = _pairs_named(lines)
        if len(named) == 1:
            at, match = directions[0]
            signal = _signal_at(lines, blocks, at, match, named.pop(), start=at, pair_inferred=True)
            return ParseResult(signal)
        return ParseResult(None, "direction found, but no trading pair near it")

    # 3. No direction word: a pair with a TP and an SL still gives the direction.
    pair_lines = [(i, _pair_in(line)) for i, line in enumerate(lines) if line and _is_pair_only(line)]
    if signal := _signal_from_levels(lines, blocks, pair_lines):
        return ParseResult(signal)

    # 4. No direction word and no pair written out, as in "Jct is showing a
    #    powerful demand / Tp 0.6 / Sl 0.001720": a line that starts with a coin
    #    Bitunix lists, with a TP and an SL below it. Both parts are inferred.
    #    Posts about a result ("hit", "profit", "closed") are left alone.
    if known_symbols is not None and not _pairs_named(lines) and not _RESULT_WORD.search("\n".join(lines)):
        coin_lines = _coin_lines(lines, blocks, known_symbols)
        if signal := _signal_from_levels(lines, blocks, coin_lines, pair_inferred=True):
            return ParseResult(signal)
    return ParseResult(None, "no direction (long/short/buy/sell)")


def stated_parts(
    text: str | None, known_symbols: Collection[str] | None = None
) -> tuple[str | None, Direction | None]:
    """The pair and the direction that a text states, each None when it states none.

    For a manual trade that `parse_post` could not read as a signal: the bot
    asks the owner for whichever part is missing. A pair counts only when the
    text points to exactly one, so the bot never has to guess between two.
    """
    lines = clean(text or "")
    directions = _find_directions(lines)
    direction = _DIRECTION_WORDS[directions[0][1].group(1)] if directions else None

    pairs = _pairs_named(lines)
    if not pairs:   # no pair written in full: look for bare coin names, "ake entry cmp"
        words = (word for line in lines for word in _WORD.findall(line))
        pairs = {pair for word in words if (pair := _bare_coin(word, known_symbols))}
    return (pairs.pop() if len(pairs) == 1 else None), direction


def normalize_pair(text: str) -> str | None:
    """'Ake/usdt', 'AKE-USDT', 'ake usdt', '$AKE' or just 'ake' -> 'AKEUSDT'."""
    lines = [line for line in clean(text) if line]
    if len(lines) != 1:
        return None
    if pair := _pair_in(lines[0]):
        return pair
    words = _WORD.findall(lines[0])
    if len(words) == 1 and re.fullmatch(_COIN, words[0]) and re.search(r"[a-z]", words[0]):
        return _to_pair(words[0].removesuffix("usdt") or words[0])
    return None


def stated_levels(text: str | None) -> tuple[tuple[Decimal, ...], Decimal | None]:
    """The take profits and the stop loss a post states, wherever they are.

    For update posts such as "Check out your profit / Tp 0.5 / Sl 0.09200",
    which name no pair but repeat the levels of an earlier call.
    """
    lines = clean(text or "")
    fields = _read_fields(lines, _block_ids(lines), start=0)
    return fields["take_profits"], fields["stop_loss"]


def names_a_pair(text: str | None) -> bool:
    """True when the post writes out a trading pair in full (ake/usdt, AKEUSDT, $AKE)."""
    return bool(_pairs_named(clean(text or "")))


def mentioned_pairs(text: str | None, pairs: Iterable[str]) -> list[str]:
    """Which of `pairs` (e.g. the open positions) does this post talk about?

    Used to forward updates such as "Ake 🔥 Tp 0.6" to the owner as
    information. This never creates a trade.
    """
    body = "\n".join(clean(text or ""))
    found = []
    for pair in pairs:
        coin = re.escape(pair.lower().removesuffix("usdt"))
        if re.search(rf"(?<![a-z0-9]){coin}(?:usdt)?(?![a-z0-9])", body):
            found.append(pair)
    return found
