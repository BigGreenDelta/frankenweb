"""The launcher's internal admin API (port 9556) and its read-only stats queries.

Standard library only: the launcher runs from the image's own venv, before any
generation exists. The settings sidecar is its only intended client; the port is
never published to the host (deploy/compose.yaml).
"""
