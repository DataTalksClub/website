"""Bearer JSON adapters for the reported-join report, outcomes and appeals."""

from management_api.dispatch import admin_capability

from .admin_api import _body, _invoke, _query


@admin_capability("slack.member_joins.report")
def member_join_report(request):
    return _invoke(request, "slack.member_joins.report", _query(request))


@admin_capability("slack.member_joins.outcome")
def member_join_outcome(request, join_id):
    return _invoke(request, "slack.member_joins.outcome", _body(request, "join_id", join_id))


@admin_capability("slack.appeals.list")
def appeal_list(request):
    return _invoke(request, "slack.appeals.list", _query(request))


@admin_capability("slack.appeals.decide")
def appeal_decide(request, appeal_id):
    return _invoke(request, "slack.appeals.decide", _body(request, "appeal_id", appeal_id))
