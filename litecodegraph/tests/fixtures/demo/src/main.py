"""Demo main module."""
from lib.utils import format_tokens, compress

def run_pipeline(text: str) -> str:
    """Main pipeline: compress then format."""
    compressed = compress(text)
    return format_tokens(compressed)

def main() -> None:
    result = run_pipeline("hello world")
    print(result)
