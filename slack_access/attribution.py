from .models import Application


def attribution_fields(answers):
    """Extract the application fields from a Slack intent's answers."""

    source = answers.get("heard_from", "")
    if source not in Application.HeardFrom.values:
        return {}
    return {
        "heard_from": source,
        "heard_from_other": answers.get("heard_from_other", "")
        if source == Application.HeardFrom.OTHER
        else "",
    }
