# The one place the version lives. pyproject.toml reads it from here, the MCP server reports
# it to clients, `obs --version` prints it, and GET /api/version serves it in HTTP mode.
# Bump it in the change that should be released, then tag v<version>.
__version__ = "0.2.0"
