# Prepare and run a DTC livestream

The Website begins preparing a scheduled livestream 60 minutes before the event.
Dapier creates or reuses the event’s YouTube broadcast and stream binding,
configures the custom Zoom ingest, and the Website attaches the event cover.
Ten minutes before the event, the Website queues one announcement for the
verified watch link. Preparation and announcement stop at the scheduled start.

Open the Zoom meeting and choose **Custom Live Streaming** when you are ready.
YouTube AutoStart starts the broadcast when it receives the feed. When the
session is over, open **End Stream** next to the Zoom link in the private host
calendar copy, sign in with the host account, and select **Confirm End Stream**.
YouTube keeps the recording at the same watch link. Newly prepared broadcasts
leave YouTube AutoStop off so the host controls when the recording ends.

If the feed drops, check the original YouTube watch link and your Zoom custom
livestream. While the original broadcast remains live, use the same prepared
custom stream in Zoom. Once YouTube marks the broadcast Complete, decide how to
continue and share any replacement link yourself.

## Inspect the prepared link

Use the read-only inventory for an upcoming event or supply a specific event ID.

```bash
deploy/oneoff.sh run --name inventory-event-streams --target production \
  --session <session-id> -- python manage.py livestream_recovery inventory
```
