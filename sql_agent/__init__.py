"""LangGraph Text-to-SQL agent with server-side SQL safety checks."""

import warnings

import langchain_core  # noqa: F401  It resets the warning filters, so it has to load first.

with warnings.catch_warnings():
    # LangGraph warns about its own defaults while it is imported.
    warnings.filterwarnings("ignore", message="The default value of `allowed_objects`")
    from .database import AgentDatabase
    from .workflow import TextToSQLAgent

__all__ = ["AgentDatabase", "TextToSQLAgent"]
