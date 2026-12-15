from enum import Enum
from urllib.parse import quote


class FinishTestRunStatus(str, Enum):
    """
    ACCEPTED: the run is known and will be finished (not "finished" yet)
    QUEUED: the start is still being processed; unconfirmed
    ALREADY_FINISHED: the run was finished earlier (remembered for 24h)
    NOT_FOUND: Orangebeard does not know this run; nothing was recorded
    NOT_STARTED: client side, the run could not be started so there was nothing to finish
    UNKNOWN: no usable answer (older server, unreadable body, unknown status, finish skipped)
    """
    ACCEPTED = 'ACCEPTED'
    QUEUED = 'QUEUED'
    ALREADY_FINISHED = 'ALREADY_FINISHED'
    NOT_FOUND = 'NOT_FOUND'
    NOT_STARTED = 'NOT_STARTED'
    UNKNOWN = 'UNKNOWN'


_SERVER_STATUSES = {FinishTestRunStatus.ACCEPTED, FinishTestRunStatus.QUEUED, FinishTestRunStatus.ALREADY_FINISHED,
                    FinishTestRunStatus.NOT_FOUND}


class FinishTestRunResult:
    """What Orangebeard answered to a finish request. Never raises when built from a response."""

    def __init__(self, test_run_uuid, test_run_id: int | None, status: FinishTestRunStatus, url: str | None):
        self.test_run_uuid = test_run_uuid
        self.test_run_id = test_run_id
        self.status = status
        self.url = url

    @staticmethod
    def from_response(test_run_uuid, body, endpoint: str, project_name: str) -> 'FinishTestRunResult':
        """Tolerant: an empty or unreadable body, an unknown status or unknown fields never raise."""
        status = FinishTestRunStatus.UNKNOWN
        test_run_id = None
        if isinstance(body, dict):
            try:
                candidate = FinishTestRunStatus(body.get('status'))
                if candidate in _SERVER_STATUSES:  # a server never says NOT_STARTED
                    status = candidate
            except ValueError:
                pass
            raw_id = body.get('testRunId')
            if isinstance(raw_id, int) and not isinstance(raw_id, bool):
                test_run_id = raw_id
        url = None if test_run_id is None \
            else f"{endpoint.rstrip('/')}/p/{quote(project_name, safe='')}/test-results/{test_run_id}"
        return FinishTestRunResult(test_run_uuid, test_run_id, status, url)

    @property
    def recorded(self) -> bool:
        """True when Orangebeard has (or will have) the run: ACCEPTED, QUEUED or ALREADY_FINISHED."""
        return self.status in (FinishTestRunStatus.ACCEPTED, FinishTestRunStatus.QUEUED,
                               FinishTestRunStatus.ALREADY_FINISHED)

    def __eq__(self, other):
        return isinstance(other, FinishTestRunResult) and self.__dict__ == other.__dict__

    def __repr__(self):
        return (f'FinishTestRunResult(test_run_uuid={self.test_run_uuid}, test_run_id={self.test_run_id}, '
                f'status={self.status.value}, url={self.url})')
