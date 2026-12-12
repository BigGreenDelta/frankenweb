"""Worker mode: engines with clashing dependencies, each in its own venv and process.

host.py runs inside the engine's venv (standard library only); client.py runs in
the core and supervises it. Engine modules for the worker side live here too, and
import only the standard library, host.py and their own engine library.
"""
