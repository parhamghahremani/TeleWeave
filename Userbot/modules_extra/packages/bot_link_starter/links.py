"""
Userbot/modules_extra/packages/bot_link_starter/links.py
════════════════════════════════════════════════════════════════
Pure functions over plain data — no client, no state, no I/O.

* ``parse_bot_link``     — is this URL a startable bot link?
* ``collect_links``      — the links of a message, or of one stretch of it.
* ``locate_quote``       — which stretch of a message a quote covers.
* ``links_from_lines``   — last resort: match quoted lines by visible text.

Offsets: Telegram counts entity and quote offsets in UTF-16 code units.
Every function here works on the "surrogate" form of the text
(``telethon.helpers.add_surrogate``), where a Python index IS a UTF-16
offset, so no per-value conversion is needed. Spans returned by
``locate_quote`` are in that unit.
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from urllib.parse import parse_qs, urlparse

from telethon.helpers import add_surrogate, del_surrogate
from telethon.tl.types import MessageEntityTextUrl, MessageEntityUrl

TELEGRAM_HOSTS: frozenset[str] = frozenset({"t.me", "telegram.me", "telegram.dog"})

#: First path segments that are Telegram features, not usernames.
#: (``+hash`` and names shorter than 4 characters are rejected anyway.)
_RESERVED_PATHS: frozenset[str] = frozenset({
    "addemoji", "addlist", "addstickers", "addtheme", "boost", "confirmphone",
    "contact", "giftcode", "invoice", "joinchat", "login", "proxy",
    "setlanguage", "share", "socks",
})

#: Query keys that make a link something other than "start this bot".
_OTHER_ACTIONS: frozenset[str] = frozenset({
    "game", "startapp", "startattach", "startchannel", "startgroup",
})

_USERNAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]{3,31}")

#: A URL in plain text. The look-behind stops "about.me/x" from matching as
#: "t.me/x", and a t.me URL inside another URL from being picked up. Only
#: ASCII URL characters are consumed, so Persian punctuation ends the URL.
_PLAIN_URL_RE = re.compile(
    r"(?<![\w.\-/=@])"
    r"(?:https?://)?(?:www\.)?"
    r"(?:t\.me|telegram\.me|telegram\.dog)"
    r"/[A-Za-z0-9_\-./?=&%+#~:@!$,;*]+",
    re.IGNORECASE,
)

#: Sentence punctuation that may trail a pasted URL. "_" and "-" are NOT
#: here: both are valid at the end of a start payload.
_TRAILING = ".,;:!?*~"


@dataclass(frozen=True, slots=True)
class BotLink:
    """One startable Telegram bot link."""

    username: str
    payload: str | None
    url: str

    @property
    def command(self) -> str:
        """The text to send to the bot."""
        return f"/start {self.payload}" if self.payload else "/start"

    @property
    def key(self) -> tuple[str, str | None]:
        """Identity: the same bot with another payload is another item."""
        return self.username.lower(), self.payload


def parse_bot_link(url: str) -> BotLink | None:
    """
    Turn a URL into a :class:`BotLink`, or return None.

    This only checks the SHAPE. Whether the name really belongs to a bot is
    checked after resolving it, before anything is sent.
    """
    url = (url or "").strip()
    if not url:
        return None

    try:
        parts = urlparse(url if "://" in url or url.lower().startswith("tg:") else f"https://{url}")
        query = {k.lower(): v for k, v in parse_qs(parts.query, keep_blank_values=True).items()}
        if parts.scheme.lower() == "tg":
            # Only tg://resolve?domain=Bot&start=x names an account.
            if (parts.netloc or parts.path).lower() != "resolve":
                return None
            segments = query.get("domain", [])[:1]
        else:
            if (parts.hostname or "").lower().removeprefix("www.") not in TELEGRAM_HOSTS:
                return None
            segments = [s for s in parts.path.split("/") if s]
    except ValueError:
        return None

    # Two segments means a post or mini-app link, not the account itself.
    if len(segments) != 1:
        return None
    username = segments[0]
    if username.lower() in _RESERVED_PATHS or not _USERNAME_RE.fullmatch(username):
        return None
    if "start" not in query and _OTHER_ACTIONS & query.keys():
        return None

    payload = query.get("start", [""])[0] or None
    return BotLink(username=username, payload=payload, url=url)


def _unique(links) -> list[BotLink]:
    """Drop exact duplicates, keeping the order."""
    result: dict[tuple[str, str | None], BotLink] = {}
    for link in links:
        result.setdefault(link.key, link)
    return list(result.values())


def _entity_urls(text: str, entities):
    """Yield ``(start, end, url)`` for every link entity of surrogate *text*."""
    for entity in entities or ():
        if isinstance(entity, MessageEntityTextUrl):
            url = entity.url
        elif isinstance(entity, MessageEntityUrl):
            url = del_surrogate(text[entity.offset:entity.offset + entity.length])
        else:
            continue
        yield entity.offset, entity.offset + entity.length, url


def collect_links(
    text: str | None,
    entities=None,
    span: tuple[int, int] | None = None,
) -> list[BotLink]:
    """
    Bot links of *text*, in order of appearance, optionally limited to *span*.

    Both entities ("create link" and auto-detected URLs) and plain URLs that
    Telegram did not turn into entities are read. Where the two overlap, the
    entity wins. A link only partly inside *span* counts as selected.
    """
    surrogate = add_surrogate(text or "")
    found = list(_entity_urls(surrogate, entities))
    covered = [(start, end) for start, end, _ in found]

    for match in _PLAIN_URL_RE.finditer(surrogate):
        if not any(match.start() < end and match.end() > start for start, end in covered):
            found.append((match.start(), match.end(), match.group().rstrip(_TRAILING)))

    found.sort(key=lambda item: item[0])
    return _unique(
        link
        for start, end, url in found
        if span is None or (start < span[1] and end > span[0])
        if (link := parse_bot_link(url)) is not None
    )


def locate_quote(
    quote_text: str | None,
    quote_offset: int | None,
    full_text: str | None,
) -> tuple[int, int] | None:
    """
    Find the quote inside the message; whitespace differences are ignored.

    When the same words appear more than once, the occurrence closest to
    ``quote_offset`` (which Telegram documents as approximate) is chosen.
    """
    words = add_surrogate(quote_text or "").split()
    if not words or not full_text:
        return None

    # The look-ahead lets overlapping occurrences all be considered.
    pattern = r"(?=(" + r"\s+".join(map(re.escape, words)) + r"))"
    spans = [m.span(1) for m in re.finditer(pattern, add_surrogate(full_text))]
    if not spans:
        return None
    return min(spans, key=lambda s: abs(s[0] - (quote_offset or 0)))


def _label(text: str) -> str:
    """The words of a line, without arrows, bullets, emoji or spacing."""
    return "".join(ch for ch in text if ch.isalnum() or ch in "_-.:").lower()


def links_from_lines(
    quote_text: str,
    full_text: str | None,
    entities,
) -> tuple[list[BotLink], int]:
    """
    Read a quote line by line when it cannot be located as one stretch.

    A line holding a plain URL gives that URL. Any other line is matched to
    the message's link entities by their visible text. If a label points to
    more different targets than the quote mentions it, there is no way to
    know which was meant, so none of them is started.

    Returns ``(links, ambiguous)``: *ambiguous* counts the skipped labels.
    """
    surrogate = add_surrogate(full_text or "")
    by_label: dict[str, list[BotLink]] = {}
    for start, end, url in _entity_urls(surrogate, entities):
        link = parse_bot_link(url)
        if link is not None:
            by_label.setdefault(_label(del_surrogate(surrogate[start:end])), []).append(link)

    lines = quote_text.splitlines()
    mentions = Counter(_label(line) for line in lines)
    result: list[BotLink] = []
    ambiguous: set[str] = set()
    for line in lines:
        direct = collect_links(line)
        if direct:
            result.extend(direct)
            continue
        label = _label(line)
        matches = _unique(by_label.get(label, ())) if label else []
        if len(matches) > mentions[label]:
            ambiguous.add(label)
        else:
            result.extend(matches)

    return _unique(result), len(ambiguous)


__all__ = [
    "TELEGRAM_HOSTS",
    "BotLink",
    "collect_links",
    "links_from_lines",
    "locate_quote",
    "parse_bot_link",
]
