# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Studio's address, the problem codes and the step names of a deploy. `kirak deploy` reads them before its first
output, so this module imports nothing heavy (client.py loads httpx and keyring)."""
from __future__ import annotations

import os

STUDIO_URL = os.environ.get("KIRAK_STUDIO_URL", "https://studio.kirak.io")

# Codes of Studio's API that the CLI acts on, and the CLI's own codes for talking to Studio. Uppercase:
# deploy and Studio codes are, whichever side raises them. Studio's other codes pass through as sent.
NOT_LOGGED_IN = "NOT_LOGGED_IN"
SESSION_EXPIRED = "SESSION_EXPIRED"
NOT_ALLOWED = "NOT_ALLOWED"
CONFLICT = "CONFLICT"
BUNDLE_TOO_LARGE = "BUNDLE_TOO_LARGE"
RATE_LIMITED = "RATE_LIMITED"
WALLET_SHORT = "WALLET_SHORT"
JOB_NOT_FOUND = "JOB_NOT_FOUND"
PROJECT_NOT_FOUND = "PROJECT_NOT_FOUND"
STUDIO_AHEAD = "STUDIO_AHEAD"
DEPLOY_AHEAD = "DEPLOY_AHEAD"
DATA_LOSS_BLOCKED = "DATA_LOSS_BLOCKED"
STUDIO_UNREACHABLE = "STUDIO_UNREACHABLE"
STUDIO_ERROR = "STUDIO_ERROR"  # an answer without Studio's code, e.g. a proxy's error page
STUDIO_WARNING = "STUDIO_WARNING"  # a warning of Studio's that came without a code
VALIDATE_WARNING = "VALIDATE_WARNING"  # a kirak validate warning Studio reported without a code
NO_PROJECT = "NO_PROJECT"
POLL_FAILED = "POLL_FAILED"
JOB_TIMEOUT = "JOB_TIMEOUT"
DRAFT_WAITING = "DRAFT_WAITING"  # uploaded to a draft instance, which the user finishes in Kirak Studio
DRAFT_STATUS = "draft_waiting"  # the `status` of that answer, Studio's and the CLI's `data`
CANCELLED = "CANCELLED"
CANCELLED_MESSAGE = "Cancelled. Nothing was deployed."

# Besides Studio's job steps (the keys of _STEP_PROGRESS), track_progress reports these to its progress callback
STEP_REUSED = "reused"  # the upload joined a job still running for the same files; its steps follow
STEP_DONE = "done"
STEP_STOPPED = "stopped"  # the job failed, or the CLI stopped waiting
STEP_EXTRACTING = "extracting"  # Studio's first job step
# The CLI's own steps, which execute_deploy reports to the same callback before Studio's
STEP_PROJECT = "project"
STEP_STUDIO = "studio"
STEP_SECRETS = "secrets"
STEP_UPLOAD = "upload"
