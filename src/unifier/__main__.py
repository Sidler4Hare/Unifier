"""Installed entry point: shortcuts and diagnostics share one user root."""
from unifier.cli import main

raise SystemExit(main(installed=True))
