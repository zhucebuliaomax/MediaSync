import re

import httpx


def error_summary(error: object, action: str) -> str:
    """Only expose the operation and HTTP status. Plugin errors can contain credentials."""
    if isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
    else:
        # Bundled plugins may already have converted HTTPStatusError to text.
        match = re.search(r"(?:Client|Server) error '([45]\d{2})\b", str(error))
        status = int(match[1]) if match else None
    return f"{action}（HTTP {status}）" if status else action
