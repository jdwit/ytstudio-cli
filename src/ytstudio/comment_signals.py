"""Deterministic triage signals for comments. No model; evidence for the agent and the human."""

import re
import unicodedata
from difflib import SequenceMatcher

# Scheme, "www." or a bare host followed by a path ("t.me/x", "wa.me/123").
_LINK = re.compile(
    r"(?:https?://|www\.)([a-z0-9.-]+\.[a-z]{2,})|\b([a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,})/",
    re.IGNORECASE,
)
_YOUTUBE_HOSTS = ("youtube.com", "youtu.be")
_NON_WORD = re.compile(r"[\W_]+")

# Shorter normalized texts ("nice video") repeat by chance, so they never count as duplicates.
DUPLICATE_MIN_LENGTH = 15
IMPERSONATION_RATIO = 0.85


def link_hosts(text: str) -> list[str]:
    hosts = []
    for m in _LINK.finditer(text):
        host = (m.group(1) or m.group(2)).lower().rstrip(".")
        host = host.removeprefix("www.")
        if host not in hosts:
            hosts.append(host)
    return hosts


def is_youtube_host(host: str) -> bool:
    return any(host == h or host.endswith("." + h) for h in _YOUTUBE_HOSTS)


def normalize(text: str) -> str:
    """Casefold and drop punctuation, emoji and spacing, so near-identical copies compare equal."""
    text = unicodedata.normalize("NFKC", text).casefold()
    return _NON_WORD.sub(" ", text).strip()


def _name_key(name: str) -> str:
    # authorDisplayName now carries the @handle. Strip it so "@chan" matches "Chan".
    return _NON_WORD.sub("", normalize(name.removeprefix("@")))


def impersonation_suspect(
    author: str, author_channel_id: str, owner_id: str, owner_names: list[str]
) -> bool:
    """Display name close to the channel's title or handle, posted from another channel."""
    if not owner_id or not author_channel_id or author_channel_id == owner_id:
        return False
    key = _name_key(author)
    if not key:
        return False
    for name in owner_names:
        target = _name_key(name)
        if target and SequenceMatcher(None, key, target).ratio() >= IMPERSONATION_RATIO:
            return True
    return False


def duplicate_map(comments: list) -> dict[str, str]:
    """Map comment id -> id of the earliest earlier copy of the same text.

    An earlier copy counts when it is on another video or from the same author.
    Different authors with the same text on one video do not count.
    """
    groups: dict[str, list] = {}
    for c in comments:
        key = normalize(c.text)
        if len(key) >= DUPLICATE_MIN_LENGTH:
            groups.setdefault(key, []).append(c)

    result = {}
    for group in groups.values():
        group.sort(key=lambda c: c.published_at)
        for j, c in enumerate(group):
            for prev in group[:j]:
                same_author = c.author_channel_id and c.author_channel_id == prev.author_channel_id
                if c.video_id != prev.video_id or same_author:
                    result[c.id] = prev.id
                    break
    return result
