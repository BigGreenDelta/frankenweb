"""The settings and stats site: a sidecar that talks to the launcher's admin API.

Stack: the standard library only (http.server, html.escape, hmac). The image runs
fw, the launcher and this site from its own small venv, installed without
dependencies, so the site works before any generation exists and while the live
one fails verify, which is exactly when it is needed. A handful of server-rendered
pages needs no framework, and no new pins means nothing new to lock or audit.
"""
