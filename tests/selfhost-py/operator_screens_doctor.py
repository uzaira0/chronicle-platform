"""Main screens of chronicle doctor and chronicle status (collected by operator_screens.screens()).

The doctor screens are composed from doctor rows by chronicle_ops.doctor_view.screen(): the summary
message with the rows as fields["list_items"], so ui.render and ui.export take them like any message;
chronicle status is the same, one row per service (doctor_view.status_screen)."""
import sys

from chronicle_ops import doctor_view, ui

STATUS_OK = "\n".join([
    '{"Service":"backend","State":"running","Health":"healthy"}',
    '{"Service":"db-backup","State":"running","Health":"healthy"}',
    '{"Service":"migrate","State":"exited","ExitCode":0}',
    '{"Service":"postgres","State":"running","Health":"healthy"}',
    '{"Service":"web","State":"running","Health":"healthy"}',
])
STATUS_ACTION = "\n".join([
    '{"Service":"backend","State":"running","Health":"unhealthy"}',
    '{"Service":"db-backup","State":"exited","Health":""}',
    '{"Service":"postgres","State":"running","Health":"healthy"}',
    '{"Service":"web","State":"running","Health":"healthy"}',
])

SCREENS = doctor_view.composed_screens() + [
    ("status-ok", *doctor_view.status_screen(doctor_view.services(STATUS_OK))),
    ("status-action", *doctor_view.status_screen(doctor_view.services(STATUS_ACTION))),
    ("status-none", "status.summary.none", {}),
    ("status-unread", "status.unread", {"detail": "Cannot connect to the Docker daemon at unix:///var/run/docker.sock"}),
]


def composed():
    """Every doctor and status screen is one message with list rows, so SCREENS covers them all."""
    return []


if __name__ == "__main__":
    for name, message_id, fields in SCREENS:
        print("=====", name)
        ui.render(message_id, sys.stdout, **fields)
