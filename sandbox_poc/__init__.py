"""Vercel Sandbox proof of concept.

Modules:
    settings: loads ``.env.local`` and inspects Sandbox credentials.
    verify:   offline (and optional online) installation checks.
    smoke:    creates a sandbox, runs commands, then destroys it.
"""

__all__ = ["settings"]
