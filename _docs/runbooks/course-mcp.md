# DataTalks.Club courses MCP

The standalone Streamable HTTP service lives in `services/course_mcp` in the
website repo. It reads the public, database-backed Django endpoint
`/api/mcp/courses/<resource>`. It needs no database credentials or local course
content. Its catalogue covers the Zoomcamps served by the course platform.

| Source | URL |
| --- | --- |
| Direct | https://mcp.datatalks.club/mcp |
| Official Registry | https://mcp.datatalks.club/registry/mcp |
| Claude directory | https://mcp.datatalks.club/claude/mcp |
| ChatGPT app directory | https://mcp.datatalks.club/chatgpt/mcp |

The router assigns source by URL path. The MCP client reports its own name.
Legacy Streamable HTTP clients identify themselves during initialization,
and current clients identify themselves on the request. The service logs
discovery, tool requests and results as separate JSON events. It excludes
tool arguments, responses and credentials. A missing or unsuitable client name
gets the `unidentified` class. Names associated with tests and directory probes
get the `checker` class.

## Deploy

The production service runs on `contabo-c` alongside the website through the
existing Coolify Traefik proxy, without a published container port. The
`mcp.datatalks.club` Route 53 A record points to that host. Traefik manages TLS.
Deploy the website release containing the Django endpoint first and verify
its public API. Then ship the service directory from the accepted commit:

```bash
git archive --format=tar COMMIT services/course_mcp | ssh contabo-c 'mkdir -p ~/deployments/dtc-course-mcp/COMMIT && tar -xf - -C ~/deployments/dtc-course-mcp/COMMIT'
ssh contabo-c 'cd ~/deployments/dtc-course-mcp/COMMIT/services/course_mcp && sudo -n env COURSE_MCP_REVISION=COMMIT docker compose -p dtc-course-mcp up -d --build --wait'
```

Replace `COMMIT` with the commit ID in both commands. To roll back, run the
same Compose command from the previous release directory with its commit ID.
The process keeps its compatibility sessions in memory and clients reconnect
on restart.

## Verify and measure

Run these commands from the website root. Run the SDK call against each
directory URL when it first goes live.

```bash
uv run --frozen --project services/course_mcp python services/course_mcp/smoke.py https://mcp.datatalks.club/mcp
ssh contabo-c 'sudo -n journalctl CONTAINER_TAG=dtc-course-mcp --since "10 minutes ago" -o cat --no-pager'
```

For week one, replace the time range with the seven days starting at listing
time. This query counts each successful tool call that returned public course
page data once, grouped by source and client name.

```bash
ssh contabo-c 'sudo -n journalctl CONTAINER_TAG=dtc-course-mcp --since "7 days ago" -o cat --no-pager' |
  jq -Rn '[inputs | fromjson? | select(.event == "course_mcp" and .step == "tool_result" and .client_class == "client" and .outcome == "ok" and .course_data_reached == true)] | group_by([.source,.client]) | map({source: .[0].source, client: .[0].client, calls: length})'
```

Client names are self-reported. Counts reflect calls by client application and
source. Course data reaches reflect a tool returning source-backed course
facts. Website click-through and unique-learner usage require separate
measurement.
