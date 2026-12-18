"""CLI command groups."""

# course_ops adds its commands to the ``courses`` group on import.
from dtc_cli.commands import course_ops as course_ops
from dtc_cli.commands.accounts import accounts
from dtc_cli.commands.auth import login_cmd, logout_cmd, whoami_cmd
from dtc_cli.commands.certificates import certificates
from dtc_cli.commands.courses import courses
from dtc_cli.commands.events import events
from dtc_cli.commands.podcast import podcast
from dtc_cli.commands.privacy import privacy
from dtc_cli.commands.projects import projects
from dtc_cli.commands.resources import resources
from dtc_cli.commands.slack import slack
from dtc_cli.commands.sponsors import sponsors

commands = [
    login_cmd,
    logout_cmd,
    whoami_cmd,
    courses,
    events,
    podcast,
    certificates,
    sponsors,
    resources,
    projects,
    slack,
    accounts,
    privacy,
]
