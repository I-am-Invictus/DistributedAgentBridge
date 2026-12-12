"""DistributedAgentBridge: a model-agnostic MCP stdio bridge that delegates
coding tasks to remote worker agents.

The bridge separates three concepts that are easy to conflate:

- model inference endpoints (where a model is served, e.g. llama-swap),
- agent execution environments (where a coding agent actually runs),
- worker coordination (this bridge: job queue, persistence, dispatch).

Deployment details (hostnames, endpoints, model names) live only in the YAML
worker registry; core code hardcodes none of them.
"""

__version__ = "0.1.0"