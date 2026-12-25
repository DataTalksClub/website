"""Loading of the repository's ``email_templates/`` source of truth (D1.2a).

Every DTC mail purpose is one markdown file with frontmatter: ``name``,
``subject``, optional ``footer_note`` and a markdown body that is a Django
template. The file name minus ``.md`` is the template key the Relay catalog
knows. The ``import_mail_templates`` deploy step mirrors this directory into
Relay, and the template tests render every purpose from it, so both read
through this module.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path

import frontmatter
from django.conf import settings

from core.ttl_cache import MonotonicTTLCache

PLACEHOLDER = re.compile(r"\{\{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*(?:\|[^}]*)?\}\}")

#: The one call-to-action button every purpose may use (Mailchimp-style
#: "Yes, confirm"): a line of its own written as an attr_list link,
#:
#:     [Confirm your email]({{ confirm_url }}){: .button}
#:
#: is expanded on load into a table-based button with inline styles, the
#: pattern that survives Outlook and clients that strip <style>.  The same
#: expanded body reaches the Relay catalog (``import_mail_templates``) and the
#: package renderer (``override_loader``), so both send one markup.  Unexpanded
#: it would still read as a plain link.  Colours are the approved common
#: DataTalks.Club email design (Relay ``mailing/email_layouts/dtc_common.html``):
#: blue with white text, light baseline.  The two classes let that layout's dark
#: preference restyle the button; nothing else reads them.
BUTTON_LINE = re.compile(
    r"^\[(?P<label>[^\]\n]+)\]\((?P<url>[^)\n]+)\)\{:\s*\.button\s*\}[ \t]*$", re.MULTILINE
)
BUTTON_BACKGROUND = "#315f8f"
BUTTON_TEXT = "#ffffff"
BUTTON_HTML = (
    '<table role="presentation" border="0" cellpadding="0" cellspacing="0" '
    'style="margin:20px 0;border-collapse:separate">'
    '<tr><td class="btn-td" align="center" bgcolor="{background}" '
    'style="border-radius:6px;background-color:{background}">'
    '<a class="btn-a" href="{url}" style="display:inline-block;padding:14px 28px;font-size:16px;'
    'font-weight:600;line-height:1.2;color:{text};text-decoration:none;border-radius:6px">'
    "{label}</a></td></tr></table>"
)


def expand_buttons(body: str) -> str:
    """Replace every ``[Label](url){: .button}`` line with the shared button."""

    def button(match: re.Match[str]) -> str:
        return (
            "\n"
            + BUTTON_HTML.format(
                background=BUTTON_BACKGROUND,
                text=BUTTON_TEXT,
                url=match.group("url"),
                label=match.group("label").strip(),
            )
            + "\n"
        )

    return BUTTON_LINE.sub(button, body)


#: Context the package mail app provides to every template on top of the
#: purpose-specific values a send call passes.
BUILT_IN_CONTEXT = (
    "user_email",
    "user_name",
    "site_name",
    "site_url",
    "unconfirmed_email_confirm_url",
    "resend_note",
)

#: Purposes ``manage.py resend_dead_mail`` may send again (``core.mail_resend``).
#: Only these carry the note below, so only these are republished for it.
RESEND_PURPOSES = frozenset(
    {
        "academy-signup-confirm",
        "application-approved",
        "course-interest-confirm",
        "course-registered",
        "event-registration-confirmed",
        "event-registration-verify",
        "homework-submission-confirmation",
        "newsletter-confirm",
        "onboarding-completed",
        "onboarding-verify",
        "series-registration-confirmed",
        "slack-application-decision",
    }
)

#: The first paragraph of a mail that is sent again after its first delivery
#: died: an apology and the recipient's next step.  Empty on every other send.
RESEND_NOTE = "{% if resend_note %}{{ resend_note }}\n\n{% endif %}"


def with_resend_note(template_key: str, body: str) -> str:
    """Prepend the conditional re-send note for the purposes that can be re-sent."""

    if template_key not in RESEND_PURPOSES:
        return body
    return f"{RESEND_NOTE}{body}"


#: Purposes that are already verification/confirmation emails (or operator-only
#: alerts) and must never carry the automatic unconfirmed-email reminder banner.
UNCONFIRMED_BANNER_EXEMPT_PURPOSES = frozenset(
    {
        "account-verify-email",
        "newsletter-confirm",
        "onboarding-verify",
        "course-registration-confirmation",
        "course-registration-pending",
        "course-registration-claim",
        "course-interest-confirm",
        "event-registration-verify",
        "academy-signup-confirm",
        "ops-alert",
        "ops-mail-canary",
        "registration-digest-operator",
        "slack-join-ban-request",
    }
)

#: Rendered at the top of non-verification emails when the recipient account
#: still has a pending email/newsletter confirmation.  Empty string when unset.
UNCONFIRMED_EMAIL_BANNER = (
    "{% if unconfirmed_email_confirm_url %}"
    "> Your email is not confirmed yet. If you want to keep receiving our newsletter "
    "and other updates, please verify it by clicking here: "
    "[Confirm your email]({{ unconfirmed_email_confirm_url }}).\n\n"
    "{% endif %}"
)


def with_unconfirmed_email_banner(template_key: str, body: str) -> str:
    """Prepend the conditional unconfirmed-email notice for non-verification purposes."""

    if template_key in UNCONFIRMED_BANNER_EXEMPT_PURPOSES:
        return body
    return f"{UNCONFIRMED_EMAIL_BANNER}{body}"


@dataclass(frozen=True)
class MailTemplate:
    key: str
    name: str
    subject: str
    body: str
    footer_note: str
    required_context: tuple[str, ...]
    #: Placeholder names the send may leave empty. Relay rejects an empty
    #: string for any name in ``required_context``, so a key that is
    #: legitimately empty (no start date announced yet, no verify prompt
    #: due) must be declared optional in the template frontmatter instead
    #: of being passed as "". Never sent to Relay: optionality is a
    #: property of the source file, the catalog only stores what is required.
    optional_context: tuple[str, ...] = ()

    def draft(self) -> dict:
        """The Relay catalog draft document for this template.

        Relay's transactional template API stores ``markdown_body`` (it is
        what a send renders) and has no ``body`` key: sending ``body``
        would persist an empty ``markdown_body`` and the stored draft
        would differ forever, republishing on every import run.
        """

        return {
            "name": self.name,
            "subject": self.subject,
            "markdown_body": self.body,
            "required_context": list(self.required_context),
        }

    def source_digest(self) -> str:
        """sha256 of the draft this file mirrors; changes with any field the deploy pushes."""

        canonical = json.dumps(self.draft(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode()).hexdigest()


def template_dir() -> Path:
    return Path(settings.COMMUNITY_BASE["MAIL_TEMPLATE_DIR"])


def load_templates() -> list[MailTemplate]:
    """Every purpose template, ordered by key for stable output."""

    templates = []
    for path in sorted(template_dir().glob("*.md")):
        if path.name == "README.md":
            continue
        post = frontmatter.load(path)
        subject = str(post.metadata.get("subject", ""))
        body = with_resend_note(
            path.stem, with_unconfirmed_email_banner(path.stem, expand_buttons(post.content))
        )
        placeholders = _placeholders(subject, body)
        optional = optional_context(post.metadata.get("optional_context", ()), placeholders, path)
        templates.append(
            MailTemplate(
                key=path.stem,
                name=str(post.metadata.get("name", path.stem)),
                subject=subject,
                body=body,
                footer_note=str(post.metadata.get("footer_note", "")),
                required_context=tuple(
                    sorted(placeholders - set(BUILT_IN_CONTEXT) - set(optional))
                ),
                optional_context=optional,
            )
        )
    return templates


def override_loader(template_key: str) -> tuple[str, str, str] | None:
    """``MAIL_TEMPLATE_OVERRIDE_LOADER``: the package renderer reads the expanded body.

    Without it the ``ses_local``/memory renderer would read the raw file and
    draw ``{: .button}`` lines as plain links, unlike the Relay catalog.
    """

    path = template_dir() / f"{template_key}.md"
    if not path.is_file():
        return None
    post = frontmatter.load(path)
    return (
        str(post.metadata.get("subject", template_key)),
        with_resend_note(
            template_key,
            with_unconfirmed_email_banner(template_key, expand_buttons(post.content).strip()),
        ),
        str(post.metadata.get("footer_note", "")),
    )


def _placeholders(subject: str, body: str) -> set[str]:
    """Every ``{{ name }}`` the subject and body contain, built-ins included."""

    return {match.group(1) for match in PLACEHOLDER.finditer(f"{subject}\n{body}")}


def optional_context(declared, placeholders: set[str], path) -> tuple[str, ...]:
    """The frontmatter ``optional_context`` list, validated against the file.

    An optional name that the template never uses is a typo that would
    silently weaken the catalog, so it fails closed.
    """

    if declared is None:
        return ()
    if isinstance(declared, str):
        declared = [declared]
    try:
        names = [str(name).strip() for name in declared]
    except TypeError as exc:
        raise ValueError(f"{path.name}: optional_context must be a list of names") from exc
    optional = tuple(sorted(name for name in names if name))
    unknown = [name for name in optional if name not in placeholders]
    if unknown:
        raise ValueError(f"{path.name}: optional_context names no placeholder: {unknown}")
    return optional


def required_context(subject: str, body: str) -> tuple[str, ...]:
    """Template variables the purpose must receive from its send call.

    The package's built-in context (user, site) is excluded: a send never
    passes those, the package always does. ``load_templates`` additionally
    subtracts the file's ``optional_context``; this helper reports the raw
    placeholder set so the catalog derivation stays in one place.
    """

    return tuple(sorted(_placeholders(subject, body) - set(BUILT_IN_CONTEXT)))


_PUBLISHED_VERSION_CACHE: MonotonicTTLCache[str, int] = MonotonicTTLCache(
    ttl_seconds=60.0,
    invalidated_by_labels=frozenset({"core.mailtemplatepublication"}),
)


def _fetch_published_version(template_key: str) -> int:
    from core.models import MailTemplatePublication

    row = MailTemplatePublication.objects.filter(key=template_key).only("version").first()
    return row.version if row is not None else 1


def published_version(template_key: str) -> int:
    """``MAIL_TEMPLATE_VERSION_RESOLVER``: the catalog version to pin.

    ``import_mail_templates`` records what Relay answered per purpose
    (``core.MailTemplatePublication``) and ``refresh_mail_template_versions``
    moves the row to a compatible version published with the Relay CLI; an
    unknown key keeps the package's unresolved default 1 instead of guessing.
    Each delivery stores the answer once at enqueue, so a later pin change
    never touches a pending or retried delivery.
    """

    from django.db import router

    from core.mail_preflight import current_preflight
    from core.models import MailTemplatePublication

    snapshot = current_preflight(router.db_for_read(MailTemplatePublication))
    if snapshot is not None and snapshot.purpose == template_key:
        return snapshot.version
    return _PUBLISHED_VERSION_CACHE.get_or_compute(
        template_key, lambda: _fetch_published_version(template_key)
    )
