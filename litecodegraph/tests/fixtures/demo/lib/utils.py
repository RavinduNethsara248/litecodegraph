"""Utility functions for token processing."""

class TokenStats:
    """Stats about a token stream."""
    def __init__(self, count: int = 0):
        self.count = count

    def summary(self) -> str:
        return f"total={self.count}"

class CompressedStats(TokenStats):
    """Extended stats for compressed streams."""
    def ratio(self) -> float:
        return self.count / 100.0

def format_tokens(text: str) -> str:
    """Format a token string."""
    return f"[{text.strip()}]"

def compress(text: str) -> str:
    """Compress text (demo)."""
    return " ".join(text.split())
