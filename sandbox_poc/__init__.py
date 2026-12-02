"""Vercel Sandbox proof of concept.

Modules:
    settings:  loads ``.env.local`` and inspects Sandbox credentials.
    verify:    offline (and optional online) installation checks.
    smoke:     creates a sandbox, runs commands, then destroys it.
    execution: runs Python in a throwaway sandbox and returns a typed result.
    ingestion: validates CSVs, profiles them, and builds a data-free schema.
    context:   loads project skills and builds the short system prompt.
    llm:       streams one analysis script from the Vercel AI Gateway.
    snapshot:  builds the one-time pandas + matplotlib runtime.
"""

__all__ = ["settings"]
