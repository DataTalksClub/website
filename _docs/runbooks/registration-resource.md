# Post-registration resource totals

Run the report from the current production release. The start and end are
inclusive UTC dates. Omitting `--through` includes the current partial UTC day.

```bash
uv run python manage.py registration_resource_totals --since YYYY-MM-DD --through YYYY-MM-DD
```

Use the production one-off runner to read the live totals from the serving
release, with your session ID for the job label.

```bash
deploy/oneoff.sh run --name registration-resource-totals --session SESSION_ID -- \
  /app/.venv/bin/python manage.py registration_resource_totals --since YYYY-MM-DD
```

Read the totals from the output log path the runner prints.

The report shows confirmed course registrations, card views, card clicks and
PDF downloads. Each rate is the corresponding count times 1,000 divided by the
number of registration rows with a confirmation timestamp in the same period.
Choose complete UTC days after rollout for the case study. The rollout day
can include registrations made earlier that day.

A view means the server rendered the card in a confirmation response. A click
means the card link was requested with a valid confirmation-browser token. A
download means the attributed file endpoint built a successful PDF attachment
response. The server cannot tell whether the learner saved or read the file.
These are request totals. Repeat requests can count. The daily counter rows
contain only the resource slug, UTC date, metric and total.
