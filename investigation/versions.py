"""Version identifiers recorded with every investigation job (no heavy imports)."""

AGENT_VERSION = "react-agent-v3"  # v3: application-validated outcome semantics, window-scoped novelty


# Fixed evidence-plus-summary baseline (Phase 6): an evaluation strategy, not an API option.
BASELINE_VERSION = "fixed-evidence-baseline-v1"
STRATEGIES = ("react", "baseline")


def execution_versions(strategy: str = "react") -> dict:
    """Versions that must match between the requester of a job and the worker that runs it. The
    strategy is part of the agent version, so ReAct and baseline workers never run each other's jobs."""
    from investigation.prompts import BASELINE_PROMPT_VERSION, PROMPT_VERSION
    from investigation.tools import TOOL_SCHEMA_VERSION

    if strategy == "baseline":
        return {"agent_version": BASELINE_VERSION, "prompt_version": BASELINE_PROMPT_VERSION,
                "tool_schema_version": TOOL_SCHEMA_VERSION}
    return {"agent_version": AGENT_VERSION, "prompt_version": PROMPT_VERSION, "tool_schema_version": TOOL_SCHEMA_VERSION}
