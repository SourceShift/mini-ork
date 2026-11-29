"""A2A (Agent2Agent) protocol support for the mini-ork web server.

This package turns ``mini-ork serve`` into an A2A v1.0/v0.3 server:

* :mod:`mini_ork.a2a.config` — reads ``<home>/config/a2a.yaml`` and fails closed.
* :mod:`mini_ork.a2a.card` — builds the public Agent Card.
* :mod:`mini_ork.a2a.protocol` — pure shaping helpers (parts, states, parts),
  with no home, DB or filesystem access.
* :mod:`mini_ork.a2a.store` — the per-key task ownership store.

The HTTP surface lives in :mod:`mini_ork.web.routes.a2a`. A task is a run: the
task id is the run id, and the task store maps it to the API key that created
it so one client can never read another's work.
"""

from __future__ import annotations

__all__ = ["card", "config", "protocol", "store"]
