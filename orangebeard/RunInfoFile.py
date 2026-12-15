import json
import os

ENV_VARIABLE = 'ORANGEBEARD_RUN_INFO_FILE'


def append_run_info(result, project: str, endpoint: str, reason: str = None) -> None:
    """
    Appends one JSON line per run to the file named by ORANGEBEARD_RUN_INFO_FILE, so a later pipeline step can find
    the run(s) of this job. Nothing is written when the variable is not set. Failures are printed, never raised.

    The keys are kept identical across the Orangebeard clients by hand. Add a schema version when anything starts parsing the line.

    reason: only for NOT_STARTED: the HTTP status or error class. Never the token.
    """
    path = os.environ.get(ENV_VARIABLE)
    if not path:
        return
    try:
        line = {
            'testRunUUID': str(result.test_run_uuid) if result.test_run_uuid is not None else None,
            'testRunId': result.test_run_id,
            'status': result.status.value,
            'url': result.url,
            'project': project,
            'endpoint': endpoint,
        }
        if reason is not None:
            line['reason'] = reason
        # one newline-terminated write in append mode: lines of parallel processes do not interleave
        data = (json.dumps(line) + '\n').encode('utf-8')
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)
    except Exception as error:
        print(f'Orangebeard: could not write the run info to {path}: {error}')
