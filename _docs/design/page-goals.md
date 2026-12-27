# Page goals

Every public page on DataTalks.Club has **one primary goal** and a clear set of
**roles** it plays to serve that goal. Before creating or changing any page,
check its entry here (or add one if introducing a new page type):

- **One primary goal per page.** Everything on the page exists to help the
  visitor complete that goal.
- **One primary CTA per page** (`.cta-primary`, green). It may repeat at the
  hero and closing band with the same label and destination, so a reader who
  scrolls does not have to scroll back.
- **Everything else is secondary or moved elsewhere.** Supporting paths
  (community join, self-paced materials, LMS workspace tools, archive links,
  cross-sell) use secondary styling (`.cta-secondary`, `.band-link`, tabs) or
  live on their own dedicated page — never as equal-weight buttons in one
  cluster with the primary CTA.

This document complements `_docs/design/design-system.md` (visual primitives and
page shell) and `_docs/design/landing-pages.md` (layout blueprints for Academy
and course landings).

---

## Page types

### Consulting (`/consulting`)

- **Primary goal:** Help companies qualify for a consulting engagement with Alexey Grigorev.
- **Primary CTA:** The `AI consulting 2027` qualification form.
- **Roles:** Introduce the practice and its personal delivery, explain the three
  service niches and hands-on process, and set expectations for availability, scope,
  and location.

### 1. Homepage (`/`, anonymous landing)

The homepage is a **landing page** for first-time and returning signed-out
visitors. It is not a full directory or an LMS dashboard.

- **Primary goal:** Orient a visitor to what DataTalks.Club is and convert them
  into taking the first step — **exploring the free courses** (or **creating a
  free account** to join the community and cohorts).
- **Primary CTA:** One primary action in the hero and closing band; secondary
  actions (newsletter digest, Academy comparison, individual content links) must
  not compete as equal-weight primary buttons.
- **Roles the homepage plays:**
  1. **Immediate positioning (hero):** State who the community is for (data &
     AI practitioners and learners), what it offers (free hands-on courses,
     events, community), and scale (155,000+ newsletter subscribers, 100,000+ in Slack) within the first
     screen.
  2. **Learning-by-doing narrative:** Show the progression from following
     tutorials to building and sharing real projects with community support.
  3. **Community activity overview:** Introduce what exists in the community
     (free courses, live events, podcast, articles, Wiki) so a visitor sees the
     breadth without being overwhelmed.
  4. **Free courses showcase:** Highlight active and upcoming free zoomcamps so
     learners can jump straight into a course.
  5. **Academy pointer:** The Academy is not the homepage's focus (owner,
     2026-12-05). It gets the top announcement banner only; there is no
     comparison section and no note under the course cards.
  6. **Social proof & trust:** Real graduate stories and sponsors, placed after
     the visitor understands what is offered.
  7. **Low-friction fallback:** Weekly newsletter digest for visitors who are
     not ready to join yet (clearly distinct from joining the community/Slack).
- **Signed-in homepage (`/`, `templates/core/member_home.html`):** Plays a
  different role — a personal workspace hub showing enrolled courses, due-soon
  homework/projects, and upcoming events.

---

### 2. Course pages

Course pages have three distinct layers. Mixing them on one page confuses
first-time visitors.

#### 2a. Course catalogue (`/courses`, `courses/templates/courses/course_list.html`)

- **Primary goal:** Help the visitor **choose the right free course** and open
  its course landing page.
- **Primary CTA:** `Explore the courses` (scrolls to the filterable catalogue).
  The closing fallback for visitors who did not find a match is a single
  newsletter subscribe action (`Subscribe to the digest`), with `Join Slack`
  strictly secondary.
- **Roles the page plays:**
  1. **Value proposition:** Make immediately clear that all zoomcamps are free,
     practical, project-based, and community-supported.
  2. **How zoomcamps work:** Explain the 4-step flow (register → watch & build
     weekly → submit homework → ship a peer-reviewed project for a certificate)
     before asking the visitor to pick a course.
  3. **Guided matching & filtering:** "Which course fits me?" shortcuts plus
     topic/level/tool/length/status filters and uniform course cards.
  4. **Social proof & objection handling:** Learner project gallery pointer,
     course-specific graduate reviews, and a single-column FAQ.

#### 2b. Course family landing (`/courses/<family>`, `courses/templates/courses/course_family.html`)

- **Primary goal:** **Get the person to register for the course** (register for
  the open cohort, apply when approval-gated, or register interest for the next
  cohort). For signed-in learners already enrolled in a cohort, the primary goal
  becomes returning to their cohort workspace (`Continue in the <id> cohort`).
- **Primary CTA:** One primary registration button (`courses/_family_primary_action.html`),
  repeated identically in the hero and closing panel (and in the cohort card of
  the join section). Each one is an anchor to the page's own `#register`
  section.
- **The page is the registration page (owner decision 2026-12-06).** The
  `#register` section (`courses/_registration_panel.html`, one state include
  per state, `courses/views/registration_panel.py`) holds the one form: a new
  visitor registers or applies in one form (email or Google/GitHub/Slack,
  profile, application questions, newsletter box) and finishes by confirming
  the emailed link; a member sees one click, or only the missing fields plus
  an "Is this still correct?" summary. `GET /courses/register/<campaign>/`
  301s to `/courses/<family>?<query>#register`; that URL stays the forms'
  POST target and the standalone page for a campaign with no family. Every
  round trip (errors, sign-in `next=`, the confirm link) returns to
  `/courses/<family>#register`.
- **What is secondary or moved elsewhere:**
  - **Course materials / self-paced route:** Secondary option (not equal-weight
    with cohort registration in the hero or closing cluster). Lives as a
    secondary card/link in the "How the course works" / "Join the course"
    section.
  - **LMS links (cohort editions, submission deadlines, homework/project
    submission links, leaderboard, dashboard):** Belong on the cohort LMS page,
    not mixed into the public landing for anonymous visitors.
  - **Community join (Slack):** Mentioned as a benefit of joining the cohort;
    not a competing CTA button in the course hero or closing cluster.
  - **Materials access policy:** Whether course materials stay public or go
    behind free registration is an open product decision (Hub intake `a05132cb`,
    PR #563). Materials are currently public; do not gate them without an
    explicit decision.
- **Roles the page plays:**
  1. **Outcome & key facts (hero):** Course title, concrete outcome, key facts
     strip (free, next cohort date, format, syllabus size, weekly time, docs),
     and the single primary registration CTA.
  2. **Fit check:** Starting point and prerequisites ("Who it's for") so the
     visitor can quickly decide if the course matches their level.
  3. **Progression & overview:** 3-stage journey, overview, and live outcome
     numbers (cohorts, sign-ups, projects, graduates).
  4. **How the course works:** Clear distinction between joining a live cohort
     (primary) and studying self-paced (secondary).
  5. **Syllabus overview:** Module titles and tangible outputs without LMS
     submission clutter.
  6. **Project, certificate & graduate proof:** Final project summary, passed
     learner projects, certificate preview, and graduate stories for this
     course.
  7. **Objection handling & closing conversion:** Single-column FAQ and closing
     registration panel.

#### 2c. Cohort LMS page (`/courses/<family>/<cohort>`, `courses/templates/courses/course.html`)

- **Primary goal:**
  - For **unregistered visitors** landing on an open or archived cohort:
    **register for the cohort** (or the next edition).
  - For **enrolled learners**: **complete the cohort's modules, homework, and
    projects** on schedule.
- **Primary CTA:** At most **one** primary button in `.course-actions`
  (register for the cohort / next edition when not enrolled, or open course
  materials when already enrolled/registered).
- **What is secondary or moved elsewhere:**
  - **Workspace sections** (Leaderboard, Dashboard, Project submissions, Edit
    course profile, Download Certificate) sit in a
    secondary navigation strip (`.cohort-tabs`), never as a wrapping cluster of
    5–7 equal-weight buttons alongside registration.
  - **Personal status badges** (`Not submitted`, `Already scored`, status
    column) belong to signed-in learners only, never shown to anonymous guests.
- **Roles the page plays:**
  1. **Enrollment / registration entry** for unregistered visitors.
  2. **Learner progress summary** (score, submitted modules) for signed-in
     learners.
  3. **Cohort schedule & assignments** (modules, homework deadlines, projects,
     timezone/calendar feed).
  4. **Workspace navigation** via tabs to the leaderboard, the dashboard,
     and the submissions.

#### 2d. Course module (`/courses/<family>/<module>`, `courses/templates/courses/shared_module.html`)

- **Primary goal:** **Get the learner into the module's next lesson** (a
  visitor who is not signed in: into registration while the course has one
  open).
- **Primary CTA:** One `.cta-primary` in the header, from the reader's
  progress: `Start lesson 1`, `Continue with lesson N`, `Continue to module
  N+1`; `Register to start lesson 1` for a visitor while registration is open.
- **What is secondary:** the module rail (this module's lessons and homework,
  the previous and next module, the way back to the course), the homework
  card's link, recordings, code and notes.
- **Roles the page plays:**
  1. **Syllabus:** what you'll build, the outcomes, the lessons grouped into
     parts with descriptions and lengths.
  2. **Place in the course:** the module rail (AISL layout: one module), with
     progress for a signed-in learner.
  3. **Homework:** part of the content on the self-paced page (no status, no
     date); a running cohort's status, due date and project attempts only
     while that cohort runs.
  4. **Further material:** workshop recordings, the code link, community notes.

#### 2e. Project page (`/courses/<family>/<cohort>/project/<project>`, `courses/templates/projects/project.html`)

- **Primary goal:** **Get the learner through the project's current step**:
  submit, then review peers, then see the result. The step is the phase of the
  project's timeline (`courses.services.project_timeline`).
- **Primary CTA:** one per phase. While submissions are accepted: the form's
  `Submit` (a signed-out visitor: `Log in to submit`). In peer review, for a
  submitter with reviews left: `Review your peers`. Once results are out, for a
  submitter: `See your results`. In every other phase the page has no primary
  action, only links.
- **What is secondary:** the brief, the evaluation criteria link, the module
  rail, project statistics, the link to the peer-reviews page outside peer
  review.
- **Roles the page plays:**
  1. **What comes next and when:** the one state notice names the current
     phase, the next step and its date (submission deadline, start of peer
     review, peer-review deadline, where results appear).
  2. **The brief:** what to build.
  3. **The submission:** the form while it saves, the saved submission after.

#### 2f. Peer-reviews page (`/courses/<family>/<cohort>/project/<project>/eval`, `courses/templates/projects/eval.html`)

- **Primary goal:** **Get a submitter through the reviews they owe** before
  the peer-review deadline.
- **Primary CTA:** none of its own: the list of assigned reviews is the
  action, each row a link into its review form.
- **Roles the page plays:**
  1. **Before reviews are assigned:** the same state notice as the project
     page, so the learner reads when peer review starts and by when the reviews
     are due instead of an undated "not open".
  2. **During peer review:** progress (k of N), the deadline, the assigned
     and the volunteered reviews.
  3. **After:** that peer review is closed.

---

### 3. Events

#### 3a. Events index (`/events`, `templates/public/events.html`)

- **Primary goal:** Help the visitor **find an upcoming live event** and open
  its detail page to register (or browse past event recordings).
- **Primary CTA:** Opening an upcoming event card; view toggles
  (Upcoming / Past) and calendar subscription are secondary controls.
- **Roles the page plays:**
  1. **Upcoming schedule:** Chronological list of upcoming live streams,
     webinars, and workshops with date, speakers, and event type.
  2. **Archive discovery:** Switch to past events and recordings.
  3. **Calendar subscription:** Secondary link to subscribe to the events
     calendar.

#### 3b. Event detail (`/events/<slug>`, `templates/public/event_detail.html`)

- **Primary goal:** **Get the visitor to register for the upcoming event** (or
  **watch the recording** for a past event).
- **Primary CTA:** `Register` submit button on the event registration form
  (`.cta-primary`).
- **What is secondary:** Event Q&A link, add-to-calendar, YouTube/recording
  links, the course-cohort chip, and related content use secondary controls
  (`.cta-secondary` / `.band-link` / `a.chip-link`).
- **Roles the page plays:**
  1. **Event overview:** Title, date/time in the visitor's timezone, event type,
     and what will be covered.
  2. **Registration conversion:** Embedded registration form with minimal
     friction.
  3. **Speaker credibility:** Speaker bios and links.
  4. **Participation & follow-up:** Q&A link and recording embed once available.
     The Q&A is always the website's own room (`Q&A → Ask a question`); for an
     event of a course cohort with a shared room it reads `Course Q&A` and
     opens that room. Never an external Q&A service.
  5. **Course context:** an event that is part of a course cohort carries one
     chip under the title linking the cohort page (the same chip on its
     `/events` card).
- **Layout:** two columns, after the homepage event tiles. Left: the event art
  drawn in HTML (`public/_event_art.html`: kind pill, speaker portraits, names,
  date and time, no title), then the facts as a short list (where to watch or
  the recording, registered count, Q&A), then the sponsor. Right: the trail
  flush on the title, Registration, About the event, About the speakers. A
  phone stacks trail, title, art, facts, registration, description, speakers.
  Each fact appears once: the date lives in the art (the facts do not repeat
  it), the speakers in the art and in their own section only, and the
  generated banner PNG is the og/social image and list art only.

---

### 4. Podcast

#### 4a. Podcast hub (`/podcast`, `templates/public/podcast_hub.html`)

- **Primary goal:** Help the visitor **pick an episode to listen to** or
  **subscribe on their preferred podcast platform**.
- **Primary CTA:** Platform subscription links / opening an episode row.
- **Roles the page plays:**
  1. **Show positioning:** What the podcast is about (conversations with data &
     AI practitioners who ship) and where to subscribe.
  2. **Episode browsing:** Season navigation and clean episode list.

#### 4b. Episode detail (`/podcast/sNN/eNN-<slug>`, `templates/public/podcast_detail.html`)

- **Primary goal:** **Play/listen to the episode** (or read its summary,
  timestamps, and transcript).
- **Primary CTA:** `Play episode` (`.cta-primary`, with the length) on a
  plain player frame under the guest's chip in the cream head. The frame
  carries no picture and no text: the generated poster/social images are for
  og:image/twitter:image only (owner review, 2026-11-26: no title-printing
  poster, no duplication). Nothing loads from YouTube or Spotify until Play
  (or a chapter time) is pressed; then the player is built in place. Without
  a YouTube video the Spotify player takes its place, at its compact height.
  Under the frame, one quiet line of text links: "Also on Apple Podcasts ·
  Spotify · YouTube", never a row of buttons. Without JavaScript, Play is a
  link to the episode on that platform.
- **Seeking never leaves the site:** every chapter and transcript time is a
  `?t=<seconds>` link on the episode's own URL. With JavaScript it plays the
  embedded video from there; the URL itself opens the page with the player
  cued at that time. Once playing and scrolled out of view, a docked
  mini-player keeps play/pause, the current chapter, the time,
  previous/next chapter, "Back to video" and a close button. The chapter
  being played is marked in the chapter list and in the transcript's rail.
- **What is secondary:** Chapters, guest card, links mentioned, topics,
  transcript fold, related episodes. Empty sections are omitted rather than
  rendered as empty placeholders.
- **Order** (patterns from the 2026-11-26 reference research; Practical AI
  is the closest model): the cream head (trail, title, season · episode ·
  date · length, guest chip with role, the player and the platform line);
  "What we talked about"; the chapters (start, title, length; first eight,
  the rest behind "Show all N chapters"); "About <guest>" (bio, labelled
  links, "More episodes with <guest>"); "Links mentioned"; "Topics in this
  episode"; the transcript (folded, `#transcript` opens it; search with a
  match count; chapter headings with their start; speaker turns with
  seeking times; a sticky chapter rail beside it on wide screens; the .txt
  download); then three related episodes and the previous/next episode. No
  tabs. Not yet: "In this episode" takeaways and grouped/annotated links,
  which need content work.
- **Roles the page plays:**
  1. **Playback & platform access.**
  2. **Scannable reference:** Summary, clickable chapters, links mentioned,
     and the transcript.
  3. **Guest context & discovery:** Guest bio, related episodes, and Wiki
     connections.

---

### 5. Academy

The Academy is the paid / Bildungsgutschein-funded, full-time intensive program
arm of DataTalks.Club. Its layout blueprint is in `_docs/design/landing-pages.md`.

#### 5a. Academy home (`/academy/`, `academy/templates/academy/home.html`)

- **Primary goal:** **Get the prospective student onto the Academy waitlist**
  (or into the right program page to evaluate fit).
- **Primary CTA:** Waitlist CTA (`.cta-primary`, repeated at hero and closing
  waitlist panel). Program track cards use `.cta-secondary`.
- **Roles the page plays:**
  1. **Positioning & key facts:** Explain what the full-time intensive Academy
     is, who it is for, and key facts (start, format, language, funding).
  2. **Program selection:** Present available tracks with secondary links and
     program comparison.
  3. **Funding & trust:** Explain Bildungsgutschein funding (hiding any
     unfinished sections), free info sessions, guides/recaps, and FAQ.
  4. **Waitlist conversion:** Single closing waitlist form.

#### 5b. Academy program landing (`/academy/<program>`, `academy/templates/academy/program.html`)

- **Primary goal:** **Get the visitor to join the waitlist for that program.**
- **Primary CTA:** Single waitlist action (`.cta-primary`) at hero (scrolls to
  the closing waitlist form) and closing panel.
- **Roles the page plays:**
  1. **Outcome & credibility (hero + key facts):** Frozen H1, transformation
     lede, instructor credibility, and spec strip.
  2. **Qualification:** Explicit "Who it's for" and "Who it's not for" cards.
  3. **Curriculum proof:** Overview, concrete outcomes, week-by-week syllabus,
     capstone project, and interview preparation.
  4. **Logistics & conversion:** Instructor bio, daily schedule, FAQ, and
     closing waitlist form.

---

### 6. Supporting community & content pages

- **About / Tour (`/tour` or `/about`):** Primary goal = explain what
  DataTalks.Club is and route newcomers to either free courses or creating a
  free account.
- **Blog / Articles (`/blog`, `/blog/<slug>`):** Primary goal = deliver
  practical technical reading; secondary closing pointer to related courses or
  newsletter.
- **Book of the Week detail (`/books/<slug>.html`, `templates/public/book_detail.html`):**
  Primary goal = **get the book**, with the author's answers to the community's
  questions as the proof. Primary CTA: `Get the book` (`.cta-primary`, the
  record's first link) in the head and again after the Q&A. The book's other
  links are compact `.cta-secondary` under the summary. Roles: (1) the book —
  cover, title, author chips, date and answered count; (2) the summary; (3) the
  Q&A read as an interview — asker and question, then the author's answer under
  the author's person chip, at the reading width.
- **Wiki (`/wiki/...`, canonical name "Wiki"):** Primary goal = let visitors
  explore concepts, episodes, and practitioners in the knowledge graph.
- **Slack (`/slack`) and Newsletter (`/newsletter`):** Single-purpose
  conversion pages with one action each (`Join Slack` and `Subscribe to the
  digest`), kept clearly distinct from each other and from `Create free
  account`.
- **Onboarding (`/onboarding/<action>/`, issue #670):** the one entrance
  every signup goes through (Slack and newsletter now; events, courses and
  downloads next). Four steps, each one primary action:
  - questionnaire (`onboarding/start.html`): the action's own submit
    (`Subscribe`, `Register`); a visitor gives an email, and everyone confirms
    a short bio with optional links, prefilled from the profile (the Slack
    request asks the same step on `/slack`). The newsletter
    consent box is rendered unticked and required to finish registration (and
    confirmed via double opt-in; members can unsubscribe anytime afterwards).
    "Sign in" is a plain link;
  - check your email (`onboarding/sent.html`): no primary button, the inbox
    is the next step; "Send the link again" is secondary;
  - confirm (`onboarding/confirm.html`): `Confirm my email` (the GET changes
    nothing); an expired link's page offers `Send a new link` instead;
  - result (`onboarding/done.html`): the next step: `Sign in to see your
    request` for a Slack request (a signed-in requester goes straight back to
    `/community/slack/`), otherwise `Join DataTalks.Club Slack`, which only
    opens the request page.
  `/community/slack/` sends a visitor or a member with no request yet to the
  Slack questionnaire; with a request it is the request page.
- **Community badge (`/badge`, `templates/core/community_badge.html`):** Primary
  goal = a member puts the "I'm learning at DataTalks.Club" badge on their own
  site, README or profile. Primary CTA: `Copy HTML` (`.cta-primary`); `Copy
  Markdown` is secondary and the SVG/PNG files are plain links. Wearing the
  badge is voluntary: the snippets link `https://datatalks.club/` with no `rel`
  attribute and nothing is asked in return (intake 68f81180).
- **Agent Evaluation Tool Finder (`/tools/agent-evaluation-tool-finder/`,
  `templates/core/agent_eval_tool_finder.html`):** Primary goal = LLM Zoomcamp
  registrations started by visitors who used the finder. Roles: a filter over
  the tools of the comparison article (the visitor ticks criteria, the list
  narrows) and, unticked, the complete list. Primary CTA: `Register for LLM
  Zoomcamp (free)` (`.cta-primary`) in the block under the finder; the
  Buildcamp link in that block is one plain link, and the Academy is not
  offered. Every criterion value comes from the synced tool database and
  counts only where the vendor documentation states it.
- **Community surveys (`/surveys/`, `surveys/directory.html`):** Primary goal =
  take the open community-survey edition. One row per published edition of the
  `community-survey` series, newest first, read from the survey database (drafts
  and other forms never listed): the title, then its actions only. An open
  edition's `Take the survey` is the page's one `.cta-primary` and leads its
  row (first Tab stop); a published
  archive has a compact secondary `View results`; an edition whose results are
  not published has a compact secondary `Results pending` button (a full touch
  target) to its results address.
  No counts on the directory.
- **Survey results pending (`/surveys/<slug>/results/` before publication,
  `surveys/results_pending.html`):** Primary goal = say when results will
  appear, in one paragraph, with no counts or answers. While the edition is open
  its one primary action is `Take the survey`; `All surveys` is secondary. Once
  the edition is closed with `results_public`, the same address serves the
  aggregate-only results page.
- **Newsletter (`/newsletter`):** Primary goal = subscribe. The one action is
  the signup form (email field and `Subscribe` on one row), drawn identically
  in the hero (with the subscriber-count proof line) and in the closing mint
  panel. Roles: what an issue holds, with the site's current events, course
  launches and articles listed under each part (real rows, never an invented
  issue), then the FAQ. No other primary button on the page.
