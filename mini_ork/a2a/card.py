"""Build the public A2A Agent Card from the exposed recipes.

The card is the discovery surface: one entry per configured skill, each named
after a recipe the catalog resolves. It carries both the v1.0 fields
(``supportedInterfaces`` with a JSON-RPC binding) and the v0.3 compatibility
fields (top-level ``url``, ``protocolVersion`` and ``preferredTransport``), so
either generation of client can read one document.

The base URL depends on the tier: ``simple`` uses the request's own base URL,
while ``secure`` advertises the operator's configured ``public_url`` because a
reverse proxy is what the outside world sees.

One subtlety the spec tests pin: the top-level ``url`` is the *server base* for
the secure tier (``https://host``) but the JSON-RPC *endpoint* for the simple
tier (``<base>/a2a``). ``supportedInterfaces[0].url`` is the endpoint in both.
"""

from __future__ import annotations

from pathlib import Path

from mini_ork import recipes_catalog
from mini_ork.version import __version__

from .config import A2AConfig, A2AConfigError

__all__ = ["build_agent_card"]

_NAME = "mini-ork"
_DESCRIPTION = (
    "Run a verified mini-ork recipe over the Agent2Agent protocol. "
    "Each A2A task is one recipe run."
)


def _endpoint(base: str) -> str:
    return base.rstrip("/") + "/a2a"


def _skill_entry(skill_id: str, home: Path | None) -> dict:
    recipe = recipes_catalog.find_recipe(skill_id, home)
    if recipe is None:
        raise A2AConfigError(f"a2a skill {skill_id!r} is not in the recipe catalog")
    tag = recipe.task_class or "recipe"
    return {
        "id": skill_id,
        "name": recipe.task_class or recipe.id,
        "description": recipe.description,
        "tags": [tag],
        "inputModes": ["text/plain"],
        "outputModes": ["application/json", "text/plain"],
    }


def build_agent_card(
    home: Path, config: A2AConfig, base_url: str
) -> dict:
    """Return the Agent Card for ``config`` as a JSON-ready dict."""
    if config.tier == "secure":
        if not config.public_url:
            raise A2AConfigError("secure A2A needs public_url")
        base = config.public_url
        top_url = config.public_url.rstrip("/")
    else:
        base = str(base_url)
        top_url = _endpoint(base)
    endpoint = _endpoint(base)

    return {
        "name": _NAME,
        "description": _DESCRIPTION,
        "supportedInterfaces": [
            {
                "url": endpoint,
                "protocolBinding": "JSONRPC",
                "protocolVersion": "1.0",
            }
        ],
        "version": __version__,
        "capabilities": {"streaming": False, "pushNotifications": False},
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["application/json", "text/plain"],
        "skills": [_skill_entry(skill_id, home) for skill_id in config.skills],
        # v0.3 compatibility fields.
        "url": top_url,
        "protocolVersion": "0.3.0",
        "preferredTransport": "JSONRPC",
        "securitySchemes": {
            "bearer": {"httpAuthSecurityScheme": {"scheme": "Bearer"}}
        },
    }
