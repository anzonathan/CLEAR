"""Shared test setup."""

import os

# Tests must not download the pose model; stroke tests inject a fake estimator instead.
os.environ.setdefault("CLEAR_STROKES", "0")
