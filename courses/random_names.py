import random

from pathlib import Path


RANDOM_NAMES_DIR = Path(__file__).with_name("random_names")
ADJECTIVES_PATH = RANDOM_NAMES_DIR / "adjectives.txt"
FAMOUS_PEOPLE_PATH = RANDOM_NAMES_DIR / "famous_people.txt"


def _random_name_parts(path):
    parts = []
    content = path.read_text(encoding="utf-8")
    lines = content.splitlines()
    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#"):
            continue
        parts.append(line)
    return tuple(parts)


ADJECTIVES = _random_name_parts(ADJECTIVES_PATH)
FAMOUS_PEOPLE = _random_name_parts(FAMOUS_PEOPLE_PATH)


def generate_random_name():
    adjective = random.choice(ADJECTIVES)
    famous_person = random.choice(FAMOUS_PEOPLE)

    return f"{adjective} {famous_person}"


def is_generated_name(name: str) -> bool:
    """Recognize the adjective and surname used for leaderboard pseudonyms."""
    adjective, _, surname = name.partition(" ")
    return adjective in ADJECTIVES and surname in FAMOUS_PEOPLE


def stable_random_name(seed: str) -> str:
    """A leaderboard-style name fixed for ``seed`` and not reversible to it.

    Keyed with the site secret, so the same seed always reads the same name on
    every request while the name reveals nothing about what it was made from.
    """

    import hashlib
    import hmac

    from django.conf import settings

    digest = hmac.new(
        settings.SECRET_KEY.encode("utf-8"), seed.encode("utf-8"), hashlib.sha256
    ).digest()
    adjective = ADJECTIVES[int.from_bytes(digest[:8], "big") % len(ADJECTIVES)]
    famous_person = FAMOUS_PEOPLE[int.from_bytes(digest[8:16], "big") % len(FAMOUS_PEOPLE)]
    return f"{adjective} {famous_person}"
