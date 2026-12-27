"""Site parsers registered with the community_base.content_sync engine.

D2.2a ships articles and people; D2.2b adds podcast and books; D2.2c adds
docs, faq, podwiki, media and the site pages (podcast platforms, /slack,
/newsletter) and the printable download worksheets (``downloads``);
the course catalogue copy rides on the course repositories' own sources;
the Academy pages (``academy``) are editorial content like the rest.
Importing this package performs the parser registration, so the content app's
``ready`` imports it once.
"""

from . import (  # noqa: F401
    academy,
    articles,
    books,
    consulting,
    course,
    docs,
    downloads,
    faq,
    media,
    newsletter,
    other_projects,
    people,
    platforms,
    podcasts,
    podwiki,
    slack,
    tool_finder,
)
