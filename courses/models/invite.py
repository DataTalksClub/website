"""A member's personal invite code, the ``?ref=`` value of their invite links.

One code per account, the same on every course: the course is in the link's
path (``/courses/<family>?ref=<code>``), so a single short code is enough and
the member has one thing to recognise as theirs.  The code is random, never
derived from the user id or the email, so a link exposes nothing about its
owner and cannot be enumerated into other members' attribution.

What a link *attributes* is a registration: ``CourseRegistration.referred_by``
points at the inviter's own registration for the same campaign, exactly as the
CMP referral program stored it (``courses/services/invite_links.py``).
"""

from django.conf import settings
from django.db import models


class InviteCode(models.Model):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="invite_code",
    )
    code = models.CharField(
        max_length=16,
        unique=True,
        help_text="Random public token used as ?ref= in the member's invite links.",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"invite code for user {self.user_id}"
