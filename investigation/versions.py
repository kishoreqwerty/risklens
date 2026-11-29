"""Version identifiers recorded with every investigation job (no heavy imports)."""

AGENT_VERSION = "react-agent-v3"  # v3: application-validated outcome semantics, window-scoped novelty


def execution_versions() -> dict:
    """Versions that must match between the API that requests a job and the worker that runs it."""
    from investigation.prompts import PROMPT_VERSION
    from investigation.tools import TOOL_SCHEMA_VERSION

    return {"agent_version": AGENT_VERSION, "prompt_version": PROMPT_VERSION, "tool_schema_version": TOOL_SCHEMA_VERSION}
