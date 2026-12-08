"""Email domain validation for course registration.

Two layers:

1. Typo suggestion (no network): warns on common domain typos such as
   ``gmial.com`` or ``yahooo.com`` with a "did you mean ...?" suggestion.
2. MX check (DNS, server-side): rejects domains that cannot receive mail,
   including null-MX domains ("0 ."). DNS failures/timeouts never block
   registration; they are logged and treated as unknown.

Mirrors DataTalksClub/course-management-platform
``courses/email_validation.py`` (CMP commit c2f7d87): same typo map,
same MX/null-MX semantics, same non-blocking lookup failures. The
timeout is shorter here (``DNS_LOOKUP_TIMEOUT_SECONDS``): a timeout
already means "unknown, allow", so waiting the full CMP 3 seconds only
adds tail latency to the registration POST (prod p95 ~2s on
``POST /courses/register/<slug>/``). Rejects (NXDOMAIN/NoAnswer) are
fast either way; slow domains resolve to "allow" sooner with the same
outcome.

MX answers are cached per process (``_MX_CACHE``): popular domains
(gmail, outlook, ...) never hit DNS twice, and one-off slow domains pay
the bounded timeout at most once per TTL window.
"""

import logging

import dns.resolver

from core.ttl_cache import MonotonicTTLCache

logger = logging.getLogger(__name__)

#: Bound for one MX lookup. A timeout resolves to "unknown, allow" -- the
#: same outcome as CMP's 3-second wait, without the 2s POST tail.
DNS_LOOKUP_TIMEOUT_SECONDS = 1.2

#: Per-process MX verdicts by lowercased domain: True (has MX), False
#: (definitive no-mail: NXDOMAIN/NoAnswer/null-MX), None (transient
#: DNS failure: allow, retry on next TTL expiry).
_MX_CACHE: MonotonicTTLCache[str, bool | None] = MonotonicTTLCache(
    ttl_seconds=900.0,
)

# Explicit typo map: domain typed -> domain almost certainly meant.
# Covers the common cases from registration UX reports.
DOMAIN_TYPO_MAP = {
    "hmail.com": "gmail.com",
    "gamil.com": "gmail.com",
    "gmali.com": "gmail.com",
    "gmial.com": "gmail.com",
    "gmai.com": "gmail.com",
    "gmal.com": "gmail.com",
    "gmail.co": "gmail.com",
    "gmail.con": "gmail.com",
    "gmail.cm": "gmail.com",
    "gnail.com": "gmail.com",
    "yahooo.com": "yahoo.com",
    "yaho.com": "yahoo.com",
    "yahoo.con": "yahoo.com",
    "yahoo.co": "yahoo.com",
    "hotmial.com": "hotmail.com",
    "hotmai.com": "hotmail.com",
    "hotmail.con": "hotmail.com",
    "hotamil.com": "hotmail.com",
    "outlok.com": "outlook.com",
    "outllok.com": "outlook.com",
    "outlook.co": "outlook.com",
    "outlook.con": "outlook.com",
    "iclod.com": "icloud.com",
    "icloud.con": "icloud.com",
    "protonmai.com": "protonmail.com",
}


def _split_email(email):
    raw = (email or "").strip()
    if "@" not in raw:
        return None, None
    local_part, _, domain = raw.rpartition("@")
    if not local_part or not domain:
        return None, None
    if "@" in local_part:
        return None, None
    return local_part, domain.lower()


def suggest_email_correction(email):
    """Return a corrected email address when the domain looks mistyped.

    Returns the suggested full address, or None when the domain looks
    fine (or the address is too malformed to judge).
    """
    local_part, domain = _split_email(email)
    if local_part is None or domain is None:
        return None

    mapped = DOMAIN_TYPO_MAP.get(domain)
    if mapped:
        return f"{local_part}@{mapped}"

    return None


def _mx_records_for_domain(domain):
    """Return the MX answer list for a domain, or raise on DNS failure."""
    resolver = dns.resolver.Resolver()
    resolver.lifetime = DNS_LOOKUP_TIMEOUT_SECONDS
    resolver.timeout = DNS_LOOKUP_TIMEOUT_SECONDS
    return resolver.resolve(domain, "MX")


def _has_usable_mx_answer(answers):
    for answer in answers:
        exchange = str(answer.exchange).rstrip(".").lower()
        preference = int(answer.preference)
        # Null MX (RFC 7505): "0 ." means the domain accepts no mail.
        if preference == 0 and exchange == "":
            return False
    return len(list(answers)) > 0


def _mx_lookup_uncached(domain: str) -> bool | None:
    """One DNS MX lookup without the process cache (see ``domain_has_mx``)."""
    try:
        answers = _mx_records_for_domain(domain)
    except Exception as exc:
        if _is_unknown_domain(exc):
            return False
        logger.warning("MX lookup failed for domain %r: %s", domain, exc)
        return None

    try:
        return _has_usable_mx_answer(answers)
    except Exception as exc:
        logger.warning("MX answer parsing failed for domain %r: %s", domain, exc)
        return None


def domain_has_mx(domain):
    """Check whether a domain can receive mail.

    Returns True (has MX), False (no MX / null MX), or None (DNS lookup
    failed or timed out — unknown, must NOT block registration).

    Results are cached per process for ``_MX_CACHE.ttl_seconds`` so a
    slow or failing nameserver delays one registration per TTL window,
    not every submit for the domain.
    """
    domain = (domain or "").strip().rstrip(".").lower()
    if not domain:
        return False
    return _MX_CACHE.get_or_compute(domain, lambda: _mx_lookup_uncached(domain))


def clear_mx_cache() -> None:
    """Drop cached MX verdicts (tests; a slow domain gets one fresh lookup)."""

    _MX_CACHE.clear()


def _is_unknown_domain(exc):
    """True when DNS proves the domain cannot receive mail.

    NXDOMAIN (the name does not exist) and NoAnswer (no MX records)
    are definitive: reject. Timeouts, unreachable nameservers and any
    other lookup failure are unknown: do NOT block registration.
    """
    return isinstance(exc, (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer))


def email_domain_has_mx(email):
    """MX check for a full address; malformed addresses return False."""
    _, domain = _split_email(email)
    if domain is None:
        return False
    return domain_has_mx(domain)
