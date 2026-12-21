"""Entry point for the hosted demo on Vercel. Everything lives in stockbot/web.py."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from stockbot.web import Handler  # noqa: E402


class handler(Handler):  # Vercel looks for a top-level name 'handler'
    pass
