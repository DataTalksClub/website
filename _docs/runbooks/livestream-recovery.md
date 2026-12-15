# Recover a Zoom-to-YouTube livestream

New automatic DTC streams are prepared with YouTube AutoStart on and AutoStop
off. The Website verifies these settings and the ingest binding through Dapier
before it distributes the watch link. Newly published eligible Zoom events
use automatic streaming when Dapier is configured. The existing
`EVENT_LIVESTREAM_AUTO_DEFAULT_ENABLED` override still controls automatic
enrollment.

If YouTube reports no ingest for 60 seconds while the broadcast remains live,
the Website queues a notice to the internal event operations mailbox. Give
the host the notice immediately so they can check Zoom and the original watch
URL. While the Zoom meeting is active, the Website can request up to three
restarts on the original meeting and bound stream, at least two minutes apart.
Only YouTube reporting ingest active again confirms recovery. The attendee
announcement is sent through the regular event flow.

If Zoom is no longer active, ask the host to rejoin and check whether the
original YouTube broadcast is still live. If Zoom rejects the restart or the
attempts run out, the host can use the existing custom livestream in the
original meeting. Once YouTube reports Complete, a host decision is required to
continue on another broadcast. Automatic recovery never switches the watch
URL or sends a replacement announcement. Rejoining a disconnected Zoom desktop
client remains the host's responsibility.

## Intentional finish

Use **End Stream** from the private Calendar entry. Confirm on the signed-in
DTC page to complete YouTube and preserve the replay. Ending or leaving Zoom
without that confirmation can interrupt ingest while keeping YouTube live.
Operators can also request an explicit finish from the CLI.

```bash
deploy/oneoff.sh run --name finish-event-stream --target production \
  --session <session-id> -- python manage.py livestream_recovery finish <event-id>
```

The request is durable and blocks further automatic restarts. On the next
worker tick, the Website asks YouTube to complete the broadcast without
deleting it. Use the inspection command to check `finish_confirmed_at`. An
isolated rehearsal uses the existing rehearsal finish API and retains the
Unlisted replay under the original watch ID.

## Inspect prepared broadcasts and migrate safe upcoming streams

```bash
deploy/oneoff.sh run --name inventory-event-streams --target production \
  --session <session-id> -- python manage.py livestream_recovery inventory
```

Use `inventory <event-id>` to inspect one row. The provider response lists
privacy, both AutoStart and AutoStop settings, and the bound stream ID. If an
already prepared automatic stream is more than 15 minutes away and the
original Zoom meeting and YouTube ingest are both idle, use
`livestream_recovery enable <event-id>` in the same runner. The broker
verifies the existing binding and updates YouTube content details in place.
Read back the original watch and bound stream IDs and both flags. The operation
leaves the thumbnail and existing announcement in place. Skip live, imminent,
manual and externally managed streams.
