# Wrapped share totals

Run the read-only Django report against the campaign's database:

```sh
uv run python manage.py wrapped_share_totals 2026
```

On production, run it from the serving release with the [one-off runner](coolify-production-deployments.md#zero-downtime-and-one-off-jobs):

```sh
deploy/oneoff.sh run --name wrapped-share-totals --follow -- \
  python manage.py wrapped_share_totals 2026
```

- **Public links created and stopped** come from the retained `WrappedShare` rows and include the period before the counters shipped. Repeated opt-ins with an existing link and repeated stops leave the totals unchanged. After a stop, sharing again creates a new link. Account erasure removes that account's link history.
- **Share clicks** count requests from the member's X and LinkedIn buttons to the site's share redirect. The destination receives the public recap URL tagged with the chosen channel. A click records an intent. A short-lived, random action identifier lets the site count browser retries of the same share click once. Any resulting post depends on what the member does on that platform.
- **Plays** count public recap loads from recognized browsers, including repeat opens. The channel comes from the tag on the URL. Untagged URLs, stripped tags, and manually forwarded plain URLs are direct or unattributed. The tag is a source hint and can travel with a forwarded URL.
- **Card PNGs** count successful direct browser requests for the PNG. Append `card.png?download=1` to a public recap's bare URL to request it as an attachment. The tagged X and LinkedIn recap pages carry the same tag into their social card metadata. Add `&download=1` to an already-tagged PNG URL to preserve that attribution. Recognized social unfurls and embedded image requests with browser fetch metadata are excluded. The counter sees the site's delivery, and any later save or reuse of the image happens on the recipient's device.

Wrapped exposes a plain link and has no site copy-link or native-share control. Browser copy actions and sharing outside the site only become visible when a recipient opens the public recap. HEAD, browser prefetches, known bots and revoked or unknown links do not increment the counters.

Event counts start with the instrumented deployment. The daily UTC counters in `courses_wrappedsharecount` store year, day, metric, channel and count only. This keeps the report independent of the consent-gated Umami editorial pageviews and avoids collecting account IDs, share tokens, IPs, cookies or referrers in the aggregate table.
