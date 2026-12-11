# Django app boundaries

Shared bootstrap, execution-context, redaction, command/query, and durable-work conventions are
defined in [`shared-primitives.md`](shared-primitives.md).

The website is one deployable Django project. Dependencies point from presentation and orchestration toward domain applications and `core`; domain apps do not import Studio or API code.

```text
public views   studio   api   jobs
       \         |      |     /
        application services
                  |
 accounts  content  courses  events  community_base.mail
                  |
                 core

content_sync -> content + courses + core
domains -> package mail send -> jobs -> Relay (leased call after commit only)
mail/jobs may receive identifiers from domains, but domains do not import worker tasks
```

- `core`: bootstrap configuration, health, request IDs, shared redaction, non-identity browser and
  request-boundary controls, and future audit primitives.  The decision-free threat/control
  matrix for these controls lives in [`../security/non-identity-threat-control-matrix.md`](../security/non-identity-threat-control-matrix.md);
  identity and high-risk semantics remain with their owning issues.
- `accounts`: the email-based user model, private one-to-one member profile, Slack-access
  eligibility, staff authentication, groups, permissions, and future API credentials.
- `content`: versioned GitHub-owned read models and public content presentation.
  Since D7.1 the wiki and documentation *pages* are stored by the shared
  `community_base.knowledge_base` app: the two parsers write
  `KnowledgeBasePage` rows, the app owns the storage and the documentation
  hierarchy, and `content` keeps the public routes, the templates, the page
  records read back by `content.wiki_reader` and `content.docs_reader`, the
  documentation rendering (`content.docs_rendering`, run at sync time), and the
  wiki knowledge graph (`content.wiki_content`). No public path changed: each
  page stores the path it has always served at. The graph, the search corpus and
  the declared wiki asset paths are not pages and stay `content.SyncedDocument`
  singletons the catalogue reads.
- `content_sync`: GitHub adapters and candidate-release orchestration; it may call validated
  application services in `content` and `courses`, but those domain apps never import sync
  adapters.
- `courses`: database-owned courses, cohorts, and learner workflows.
- `events` (site package, no longer an installed app since D4.1/#412): the site
  adapter over the shared `community_base.events` app, which owns the `events`
  label, schema, and product routes. It carries the DTC identity policy
  (`events.identity`: public-ID allocation, `content_id` resolution, source
  provenance in `content.EventSource`, canonical paths), the public record
  reader (`events.queries`), the derived upcoming/in-progress/past status every reader
  uses instead of the stored package status (`events.lifecycle`), the reviewed description/content imports
  (`events.content_import`, `events.eventbrite_content`), and the slug policy.
  Registration state, the `EventReminder` rows, and package studio CRUD stay package-owned;
  the mail to a confirmed seat ("you're registered" and the reminders, with the private Zoom
  link) is site-owned in `event_registrants.registrant_mail`, which replaces the package's
  reminder schedule because the package sends a purpose with no site template.
- `community_base.mail` (package app, no site app since D1.2cb): logical `EmailDelivery`
  intents, Relay idempotency/correlation metadata, redacted transport projections, the callback
  ingress and studio routes, and the Relay recipient-link ingress described below. It owns no
  canonical template body, renderer, provider adapter, provider attempt/event stack, suppression
  engine, or sender worker. `email_templates/` is the template source of truth, mirrored into
  Relay by the deploy's `import_mail_templates` step. The site side is a thin adapter:
  `course_management.package_mail` composes the purposes and keys, and
  `course_management.mail_preferences` answers the package's `MAIL_PREFERENCE_RESOLVER` from the
  category fields on the site user. The retired `email_app` and `data` apps are gone.
- `onboarding` (issue #670): the shared signup engine. It owns the person's one
  questionnaire, a profile-completion step saved on the account's
  `LearnerProfile` through `slack_access.request_details` (`EntranceAnswers`
  only keeps answers given before that step and is never written), the pending
  intent (`PendingIntent`: action kind, handler-validated opaque context,
  action answers, explicit newsletter consent, token digest, expiry,
  completion), the verification and follow-up mail, and the action-handler
  registry (`onboarding.registry`: `validate(context)` and
  `complete(user, intent) -> CompletionResult(url, message, followup)`).
  Handlers adapt the owning domain's services: Slack calls
  `slack_access.services.apply`, the event seat
  `events.registration.register_seat`, the course registration
  `courses.services.registration_flow.register_confirmed_address`, the
  worksheet `accounts.services.downloads_catalog` (its signed file link), and
  the newsletter the form's one queued Relay signup
  (`core.newsletter.queue_newsletter_subscription`). A domain form hands a
  visitor (or a member whose profile step is not done) to the questionnaire through
  `onboarding.entry`; domains never import onboarding views. The engine's
  confirm click confirms the address in `courses.services.email_verification`
  before the handler runs, so the domain registers a proven address at once
  and sends its own confirmation, which carries the Slack button
  (`followup=False`: one email per signup).
  Accounts are resolved through `accounts.services.confirmed_accounts`, and
  a ticked newsletter box becomes confirmed consent through
  `accounts.services.newsletter_consent`.
- `studio`: staff HTML presentation only; mutations call owning application services.
- `api`: versioned admin JSON presentation only; mutations call the same services as Studio.
- `jobs`: queue wrappers, scheduling, leases/fences, heartbeat, and operator diagnostics. A leased
  durable job is the only website boundary that *initiates* a Relay call, and it does so only after
  the business transaction commits. The recipient-link ingress below is the single named exception,
  and it initiates nothing: it answers a request Relay already caused.

## Relay recipient-link ingress

Relay renders open-tracking, click-tracking, and unsubscribe URLs into mail from one
`PUBLIC_BASE_URL`. That value names the public website, because `relay.datatalks.club` is an
operator surface behind OIDC and the public unsubscribe surface belongs on the website. Relay has
no public ingress and is reachable only in-VPC over plain HTTP, so the website answers those three
paths and bridges each request to Relay.

Configure Relay's production `PUBLIC_BASE_URL` as `https://datatalks.club`. It is a deployment
value, independent of the inbound request host. Links already sent with the prior
origin still depend on that origin remaining reachable.

This is a second, deliberately narrow Relay boundary, owned by the package mail app, and it is
bounded by
these rules:

- It is inbound-caused. Relay's own link brings the request; the website starts nothing.
- The website holds no recipient token logic. Hashing, lookup, scope semantics, engagement
  counters, and the unsubscribe mutation stay in Relay, which owns the recipient data. Duplicating
  them is how two codebases drift apart on a security-sensitive contract.
- Every route is anonymous, session-free, and CSRF-free, touches no website database row on the
  read path, and emits no `Set-Cookie` for an anonymous caller.
- Failure behavior is decided per route, not shared. The open pixel always returns a valid GIF. A
  click is redirected only on Relay's verdict; otherwise the reader is shown the destination and
  chooses. An unsubscribe is never refused: when Relay does not answer, the request is persisted
  and replayed by a leased durable job, which is the ordinary after-commit boundary above.
- A recipient token is identifying. It never appears in a log record, an observability event, an
  exception, or an error report, on this seam or in the access log.
- With no Relay configured the routes answer `404` and the click route never redirects, so an
  unconfigured deployment cannot become an open redirect.

Apps may depend on `accounts` for actor or ownership references and on `core` for generic primitives. Cross-domain behavior is coordinated by an application service at the owning boundary, using scalar identifiers for queued work. Circular imports are not an acceptable coordination mechanism.

Repository curriculum adapters parse an immutable source graph and pass it to the `courses`
curriculum import service. The graph types belong to the receiving domain boundary, so the course
service remains usable without importing a GitHub adapter; fetching, parsing, webhook handling,
and durable job orchestration stay outside `courses`.

`accounts.MemberProfile` is the database-owned community-membership and learner-onboarding record.
It is not `content.Person`, which remains the GitHub-owned public editorial identity for authors,
speakers, guests, hosts, instructors, and maintainers. Neither record implies the other. A future
reviewed relation may connect them, but it must not synchronize fields or grant authority.

The accounts application service is the only write boundary for member-profile values and their
temporary `CustomUser` compatibility projections. Course registration asks that service for scalar,
confirmed values and writes a deliberately minimized immutable shared-profile snapshot owned by
`courses`; it does not take ownership of the profile. Outside that snapshot, the registration owns
its normalized verified-email snapshot, target campaign/cohort snapshot, course-specific comment,
privacy-notice evidence, and optional marketing-consent evidence. Profile completion coordinates a
`SlackAccessGrant`, one package `EmailDelivery` intent, and its durable job in the same database
transaction. Workers receive only scalar identifiers, resolve the current Slack secret after
commit, and submit allowed context to Relay; Relay owns validation/rendering and transport. Thus
`accounts` never imports a worker task or stores a secret-bearing rendered message. Provider
acceptance is distinct from delivery, and an ambiguous acknowledgement is never automatically
resent. Datamailer is history: D1.2ca deleted the client and D1.2cb dropped its storage, so no
website code path reaches it and it cannot become a sender or a rollback target.
