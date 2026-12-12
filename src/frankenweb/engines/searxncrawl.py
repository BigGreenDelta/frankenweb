"""searxncrawl as a worker engine: a Fetcher (its Crawl4AI crawl) and a Searcher.

The pinned upstream package runs in the searxncrawl group's own venv; the code
that calls it there is frankenweb.workers.searxncrawl. This class is the core's
side: it only names that module; WorkerEngine does the rest.
"""

from ..workers.engine import WorkerEngine

MODULE = "frankenweb.workers.searxncrawl"


class Engine(WorkerEngine):
    MODULE = MODULE
