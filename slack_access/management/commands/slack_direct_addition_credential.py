"""Issue a service credential restricted to reporting completed Slack direct additions."""

from management_auth.services import SLACK_DIRECT_ADDITIONS_INGEST_SCOPE

from .slack_join_callback_credential import Command as CallbackCredentialCommand


class Command(CallbackCredentialCommand):
    help = "Issue the Dapier Slack direct-addition callback credential."
    identity = "service:dapier-slack-direct-additions"
    principal_name = "Dapier Slack direct additions"
    permission_codename = "ingest_direct_additions"
    credential_name = "Dapier website-slack-direct-addition"
    scope = SLACK_DIRECT_ADDITIONS_INGEST_SCOPE
    audit_action = "slack.direct_additions.credential_issued"
    audit_actor = "management:slack-direct-addition-credential"
