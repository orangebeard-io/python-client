from enum import Enum


class TestRunState(str, Enum):
    """
    RUNNING: the run is open and can be reported to
    FINISHED: the run was finished; its results are still being stored
    PROCESSED: the run was finished in the last 24 hours and its results are stored
    UNKNOWN: Orangebeard does not know this run (anymore)
    """
    __test__ = False  # not a test class, whatever its name suggests to pytest

    RUNNING = 'RUNNING'
    FINISHED = 'FINISHED'
    PROCESSED = 'PROCESSED'
    UNKNOWN = 'UNKNOWN'
