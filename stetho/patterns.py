"""Identifier formats shared by several parts of STETHO."""

import re

# Profile and board names become folder names: no separator, no leading dot or dash.
PROFILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
# Hermes creates 12 hexadecimal characters; jobs made another way may hold dashes or underscores.
CRON_JOB_ID = re.compile(r"[a-z0-9][a-z0-9_-]{5,63}")
# The target that the job actions of the example catalogue accept: other jobs get no action.
ACTIONABLE_JOB_ID = re.compile(r"[a-z0-9]{6,32}")
SENSOR_ID = re.compile(r"[a-z][a-z0-9_]{0,63}")
# The same patterns as `ActionCode` and the prescription target in the API.
ACTION_CODE = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
ACTION_TARGET = re.compile(r"[A-Za-z0-9_]{1,64}")
# The same patterns as `PrescriptionId` and `requested_by`. The identifier becomes a file name.
PRESCRIPTION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_:.-]{0,63}")
REQUESTER = re.compile(r"[^\x00-\x1f\x7f-\x9f\ud800-\udfff]{1,64}")
