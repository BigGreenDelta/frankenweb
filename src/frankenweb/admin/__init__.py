"""The launcher's internal admin API (a unix socket) and its read-only stats queries.

Standard library only: the launcher runs from the image's own venv, before any
generation exists. The settings sidecar is its only intended client; it is
never on a TCP port (deploy/compose.yaml).
"""
