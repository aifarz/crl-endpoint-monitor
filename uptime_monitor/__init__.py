"""Lightweight, headless HTTP/CRL uptime monitor.

A dependency-light asyncio monitor that periodically checks a list of HTTP(S)
targets and sends Telegram alerts when one goes down (and recovers). Designed
to run 24/7 as a systemd service. See the README for setup.
"""

__version__ = "1.0.0"
