import asyncio
import atexit
import json
import threading
import time
import uuid
import weakref
from asyncio.locks import Event
from types import MappingProxyType

import aiohttp

from urllib.parse import quote
from uuid import UUID

from aiohttp import ClientError, ClientResponseError, ClientTimeout, ConnectionTimeoutError, ContentTypeError, \
    ServerTimeoutError

from orangebeard.config import AutoConfig
from orangebeard.entity.Attachment import Attachment
from orangebeard.entity.FinishStep import FinishStep
from orangebeard.entity.FinishTest import FinishTest
from orangebeard.RunInfoFile import append_run_info
from orangebeard.entity.FinishTestRun import FinishTestRun
from orangebeard.entity.FinishTestRunResult import FinishTestRunResult, FinishTestRunStatus
from orangebeard.entity.Log import Log
from orangebeard.entity.OrangebeardParameters import OrangebeardParameters
from orangebeard.entity.Serializable import Serializable
from orangebeard.entity.StartStep import StartStep
from orangebeard.entity.StartSuite import StartSuite
from orangebeard.entity.StartTest import StartTest
from orangebeard.entity.StartTestRun import StartTestRun
from orangebeard.entity.Suite import Suite
from orangebeard.entity.TestRunState import TestRunState

_LIVE_CLIENTS = weakref.WeakSet()


@atexit.register
def _flush_live_clients_at_exit():
    """Safety net: send batched logs that were never flushed because the run was not finished properly."""
    for client in list(_LIVE_CLIENTS):
        try:
            client.flush_logs(timeout=10)
        except Exception:  # pragma: no cover - never fail interpreter shutdown
            pass


class _JsonList(Serializable):
    """A list of Serializables, serialized as a JSON array."""

    def __init__(self, items):
        self.items = items

    def to_json(self):
        return json.dumps([json.loads(item.to_json()) for item in self.items])


class OrangebeardClient:
    """
        OrangebeardClient class for interacting with the Orangebeard API.

        All API calls are executed by a private asyncio event loop that runs on a background (daemon) thread.
        Public methods return immediately (the returned UUIDs are client side placeholders that are resolved to
        the real UUIDs just in time, respecting parent/child ordering). Call finish_test_run (or flush_logs) to wait
        until everything has been sent.

        Args:
            endpoint (str): The Orangebeard API endpoint.
            access_token (str | UUID): A personal access token with the listener scope (obp_...), or a listener token
                (UUID, deprecated).
            project_name (str): The name of the Orangebeard project.
            orangebeard_config (OrangebeardParameters): Alternative way to provide the above (and more).
            log_batch_size (int): Number of logs sent by log_batch() in one request.
            log_batch_interval (float): Maximum time in seconds a log added with log_batch() waits before sending.
        """

    # For the whole run state lookup, including retries: callers wait for the answer before they report.
    _STATE_TIMEOUT = 10
    _STATE_RETRY_DELAY = 1

    # Seconds. An Orangebeard that does not answer must not keep the tests waiting.
    _CONNECT_TIMEOUT = 10
    _READ_TIMEOUT = 30
    _ATTACHMENT_TIMEOUT = 120  # sending the file counts
    _RETRY_DELAY = 2  # before the first retry; doubles for every following one
    # Reporting stops when this many requests in a row are not answered, and that lasts twice the read timeout. A short
    # outage only costs the results of that moment.
    _MAX_TIMEOUTS = 4
    _MAX_CONCURRENT_REQUESTS = 100

    def __init__(
            self,
            endpoint: str = None,
            access_token: str | UUID = None,
            project_name: str = None,
            orangebeard_config: OrangebeardParameters = None,
            log_batch_size: int = 50,
            log_batch_interval: float = 1.0
    ) -> None:
        if orangebeard_config is not None:
            endpoint = orangebeard_config.endpoint if endpoint is None else endpoint
            access_token = orangebeard_config.token if access_token is None else access_token
            project_name = orangebeard_config.project if project_name is None else project_name

        if endpoint is None or access_token is None or project_name is None:
            if orangebeard_config is not None:
                config = AutoConfig.update_config_parameters_from_env(orangebeard_config)
            else:
                config = AutoConfig.config

            endpoint = config.endpoint
            access_token = config.token
            project_name = config.project

        self.__external_run_lifecycle = False
        self.__endpoint = endpoint
        self.__access_token = access_token
        self.__project_name = project_name
        self.__connection_with_orangebeard_is_valid: bool = True
        self.__last_failure_reason = None  # HTTP status or error class of the last failed request; never the token
        self.__start_failure_reason = None
        self.__client = None
        self.__timeouts_in_a_row = 0
        self.__first_timeout = 0.0
        self.__request_slots = asyncio.Semaphore(self._MAX_CONCURRENT_REQUESTS)

        self.__uuid_mapping = {}
        self.__call_events = {}

        self.__log_batch_size = log_batch_size
        self.__log_batch_interval = log_batch_interval
        self.__log_buffer = []
        self.__log_flush_task = None

        # The client owns a private event loop on a daemon thread, so it never touches (or conflicts with) an
        # event loop of the calling thread, and API calls do not block the caller.
        self.__event_loop = asyncio.new_event_loop()
        self.__loop_thread = threading.Thread(target=self.__run_loop, name='orangebeard-client', daemon=True)
        self.__loop_thread.start()
        _LIVE_CLIENTS.add(self)

        if orangebeard_config is not None and orangebeard_config.testrun_uuid is not None:
            self.__external_run_lifecycle = True
            self.__call_events[orangebeard_config.testrun_uuid] = asyncio.Event()
            self.__uuid_mapping[orangebeard_config.testrun_uuid] = orangebeard_config.testrun_uuid
            self.__call_events[orangebeard_config.testrun_uuid].set()

    # ------------------------------------------------------------------ loop plumbing

    def __run_loop(self) -> None:
        asyncio.set_event_loop(self.__event_loop)
        self.__event_loop.run_forever()

    def __submit(self, coroutine, event: Event = None):
        """Schedule a coroutine on the client loop. The event (if any) is always released, even when it fails."""

        async def guarded():
            try:
                return await coroutine
            except Exception as error:  # a failing call must never hang dependants or finish_test_run
                print(f'Orangebeard call failed: {error}')
            finally:
                if event is not None and not event.is_set():
                    event.set()

        return asyncio.run_coroutine_threadsafe(guarded(), self.__event_loop)

    def __run_blocking(self, coroutine, event: Event = None, timeout: float = None):
        return self.__submit(coroutine, event).result(timeout)

    def close(self) -> None:
        """Stop the background loop. Optional: the loop thread is a daemon and ends with the process."""
        if self.__event_loop.is_closed() or not self.__loop_thread.is_alive():
            return
        try:
            self.flush_logs(timeout=10)
        finally:
            async def shutdown():
                if self.__log_flush_task is not None and not self.__log_flush_task.done():
                    self.__log_flush_task.cancel()
                if self.__client is not None and not self.__client.closed:
                    await self.__client.close()

            try:
                asyncio.run_coroutine_threadsafe(shutdown(), self.__event_loop).result(10)
            except Exception:
                pass
            self.__event_loop.call_soon_threadsafe(self.__event_loop.stop)
            self.__loop_thread.join(5)
            _LIVE_CLIENTS.discard(self)

    # ------------------------------------------------------------------ public API

    def start_test_run(self, start_test_run: StartTestRun, direct=False) -> UUID:
        """
        Start a new test run.

        Args:
            start_test_run (StartTestRun): The StartTestRun object containing information about the test run.
            direct: boolean indicating a standalone, direct cli call (blocks until the run is started)

        Returns:
            UUID: The UUID associated with the started test run.
        """
        temp_uuid = uuid.uuid4()
        start_test_run_event = asyncio.Event()

        self.__call_events[temp_uuid] = start_test_run_event

        coroutine = self.__exec_start_test_run(start_test_run, temp_uuid, direct)
        if direct:
            self.__run_blocking(coroutine, start_test_run_event)
        else:
            self.__submit(coroutine, start_test_run_event)
        return temp_uuid

    def start_announced_test_run(self, test_run_uuid: UUID) -> None:
        """
        Start an announced test run.

        Args:
            test_run_uuid (UUID): The UUID of the test run to be started.
        """
        start_test_run_event = asyncio.Event()
        self.__call_events[test_run_uuid] = start_test_run_event
        self.__run_blocking(self.__exec_start_announced_test_run(test_run_uuid), start_test_run_event)

    def get_test_run_state(self, test_run_uuid: str | UUID) -> TestRunState | None:
        """
        Ask whether a run is still open, for example before reporting to a run that another process started.

        Waits for the answer, at most 10 seconds. Never raises and never disables reporting.

        Args:
            test_run_uuid (str | UUID): The real UUID of the run, not one returned by this client.

        Returns:
            TestRunState | None: None when there is no usable answer (older server, no access, unreachable, timeout).
        """
        if not self.__connection_with_orangebeard_is_valid or not self.__loop_thread.is_alive():
            return None
        lookup = self.__submit(self.__exec_get_test_run_state(test_run_uuid))
        try:
            # The deadline inside the lookup is not enough: close() in another thread stops the loop, and with it the lookup.
            return lookup.result(self._STATE_TIMEOUT)
        except Exception:
            lookup.cancel()
            return None

    def finish_test_run(self, test_run_uuid: UUID, finish_test_run: FinishTestRun,
                        direct=False) -> FinishTestRunResult:
        """
        Wait for all events to finish and then finish the test run.

        Returns what Orangebeard answered: whether the run is known, its id and a link. The outcome is printed and,
        when ORANGEBEARD_RUN_INFO_FILE is set, a line is appended to that file. Never raises because of the answer.
        The status is UNKNOWN (and no line is written) when the finish was skipped or failed, and NOT_STARTED when
        the run could not be started.

        Args:
            test_run_uuid (UUID): The UUID of the test run to be finished.
            finish_test_run (FinishTestRun): The FinishTestRun object containing information about finishing the
            test run.
            direct (Bool): indication that a standalone finish call is required. True for CLI
        """
        result = self.__run_blocking(self.__exec_finish_test_run(test_run_uuid, finish_test_run, direct))
        return result if result is not None else FinishTestRunResult(test_run_uuid, None, FinishTestRunStatus.UNKNOWN,
                                                                     None)

    def start_suite(self, start_suite: StartSuite) -> list[UUID]:
        """
        Start a suite and return a list of UUIDs associated with the started suites.

        Args:
            start_suite (StartSuite): The StartSuite object containing information about the suite.

        Returns:
            list[UUID]: List of UUIDs associated with the started suites.
        """
        start_suite_event = asyncio.Event()
        temp_uuids = [uuid.uuid4() for _ in start_suite.suiteNames]
        for temp_uuid in temp_uuids:
            self.__call_events[temp_uuid] = start_suite_event

        parent_event_uuid: UUID = start_suite.testRunUUID if start_suite.parentSuiteUUID is None \
            else start_suite.parentSuiteUUID
        parent_event = self.__call_events[parent_event_uuid]

        self.__submit(self.__exec_start_suite(start_suite, temp_uuids, parent_event), start_suite_event)
        return temp_uuids

    def start_test(self, start_test: StartTest) -> UUID:
        """
        Start a test.

        Args:
            start_test (StartTest): The StartTest object containing information about the test.

        Returns:
            UUID: The UUID associated with the started test.
        """
        start_test_event = asyncio.Event()
        temp_uuid = uuid.uuid4()
        self.__call_events[temp_uuid] = start_test_event

        parent_event = self.__call_events[start_test.suiteUUID]
        self.__submit(self.__exec_start_test(start_test, temp_uuid, parent_event), start_test_event)
        return temp_uuid

    def finish_test(self, test_uuid: UUID, finish_test: FinishTest) -> None:
        """
        Finish a test.

        Args:
            test_uuid (UUID): The UUID of the test to be finished.
            finish_test (FinishTest): The FinishTest object containing information about finishing the test.
        """
        finish_test_event = asyncio.Event()
        temp_uuid = uuid.uuid4()
        self.__call_events[temp_uuid] = finish_test_event

        parent_event = self.__call_events[test_uuid]
        self.__submit(self.__exec_finish_test(test_uuid, finish_test, temp_uuid, parent_event), finish_test_event)

    def start_step(self, start_step: StartStep) -> UUID:
        """
        Start a step.

        Args:
            start_step (StartStep): The StartStep object containing information about the step.

        Returns:
            UUID: The UUID associated with the started step.
        """
        start_step_event = asyncio.Event()
        temp_uuid = uuid.uuid4()
        self.__call_events[temp_uuid] = start_step_event

        parent_event_uuid = start_step.testUUID if start_step.parentStepUUID is None \
            else start_step.parentStepUUID

        parent_event = self.__call_events[parent_event_uuid]

        self.__submit(self.__exec_start_step(start_step, temp_uuid, parent_event), start_step_event)
        return temp_uuid

    def finish_step(self, step_uuid: UUID, finish_step: FinishStep) -> None:
        """
        Finish a step.

        Args:
            step_uuid (UUID): The UUID of the step to be finished.
            finish_step (FinishStep): The FinishStep object containing information about finishing the step.
        """
        finish_step_event = asyncio.Event()
        temp_uuid = uuid.uuid4()
        self.__call_events[temp_uuid] = finish_step_event

        parent_event = self.__call_events[step_uuid]
        self.__submit(self.__exec_finish_step(step_uuid, finish_step, temp_uuid, parent_event), finish_step_event)

    def log(self, log: Log) -> UUID:
        """
        Send a log. The returned UUID can be used to attach an attachment to the log (see send_attachment).

        Args:
            log (Log): The Log object containing information to store.

        Returns:
            UUID: The UUID associated with the log.
        """
        log_event = asyncio.Event()
        temp_uuid = uuid.uuid4()
        self.__call_events[temp_uuid] = log_event

        parent_event_uuid = log.testUUID if log.stepUUID is None \
            else log.stepUUID
        parent_event = self.__call_events[parent_event_uuid]

        self.__submit(self.__exec_log(log, temp_uuid, parent_event), log_event)
        return temp_uuid

    def log_batch(self, log: Log) -> None:
        """
        Send a log as part of a batch. Cheaper than log() when producing many logs, but the server does not return
        a log id, so an attachment cannot be linked to it (use log() for that).
        Logs are sent when log_batch_size is reached, after log_batch_interval seconds, when a test is finished,
        and on finish_test_run / flush_logs.

        Args:
            log (Log): The Log object containing information to store.
        """
        log_event = asyncio.Event()
        temp_uuid = uuid.uuid4()
        self.__call_events[temp_uuid] = log_event

        parent_event_uuid = log.testUUID if log.stepUUID is None \
            else log.stepUUID
        parent_event = self.__call_events[parent_event_uuid]

        self.__submit(self.__exec_log_batch(log, parent_event), log_event)

    def flush_logs(self, timeout: float = None) -> None:
        """Send all buffered batch logs and wait until that is done."""
        if self.__event_loop.is_closed() or not self.__loop_thread.is_alive():
            return
        self.__run_blocking(self.__exec_wait_and_flush_logs(), timeout=timeout)

    async def __exec_wait_and_flush_logs(self) -> None:
        for event in list(self.__call_events.values()):  # queued calls (e.g. log_batch) must be buffered first
            await event.wait()
        await self.__exec_flush_logs()

    def send_attachment(self, attachment: Attachment) -> UUID:
        """
        Send an attachment. (to attach to a log)

        Args:
            attachment (Attachment): The Attachment object containing information about the attachment.

        Returns:
            UUID: The UUID associated with the attachment that was sent.
        """
        attachment_event = asyncio.Event()
        temp_uuid = uuid.uuid4()
        self.__call_events[temp_uuid] = attachment_event

        parent_event = self.__call_events[attachment.AttachmentMetaData.logUUID]
        self.__submit(self.__exec_send_attachment(attachment, temp_uuid, parent_event), attachment_event)
        return temp_uuid

    # ------------------------------------------------------------------ execution (runs on the client loop)

    async def __ensure_client(self):
        if self.__client is None or self.__client.closed:
            if not self.__endpoint.endswith('/'):
                self.__endpoint = self.__endpoint.rstrip('/') + '/'

            self.__client = aiohttp.ClientSession(
                base_url=self.__endpoint,
                headers={
                    "Authorization": f"Bearer {str(self.__access_token)}",
                    "Content-Type": "application/json",
                },
                raise_for_status=True
            )

    async def __make_api_request(self, method: str, uri: str, data: Serializable = None, retry_count: int = 4,
                                 stop_on_timeout: bool = False):
        async def read(response):
            try:
                return await response.json()
            except (ContentTypeError, ValueError):  # no body, or not JSON (e.g. an older server)
                return None

        return await self.__send(method, uri, read, retry_count, self._READ_TIMEOUT, stop_on_timeout,
                                 data=data.to_json() if data is not None else None)

    async def __send(self, method: str, uri: str, read, retry_count: int, read_timeout: float,
                     stop_on_timeout: bool = False, **request_arguments):
        """
        Send a request and return what `read` makes of the response, or None when it failed. Reporting stops when all
        attempts fail, or when several requests in a row are not answered.
        """
        await self.__ensure_client()
        timeout = ClientTimeout(total=None, sock_connect=self._CONNECT_TIMEOUT, sock_read=read_timeout)
        for attempt in range(retry_count):
            if attempt > 0:
                await asyncio.sleep(self._RETRY_DELAY * 2 ** (attempt - 1))
            # Wait for a slot here and not in the connection pool, to see whether reporting stopped in the meantime
            async with self.__request_slots:
                if not self.__connection_with_orangebeard_is_valid:
                    return None
                try:
                    async with self.__client.request(method, uri, timeout=timeout, **request_arguments) as response:
                        result = await read(response)
                    self.__timeouts_in_a_row = 0
                    return result
                except ClientError as error:
                    self.__last_failure_reason = f'HTTP {error.status}' if isinstance(error, ClientResponseError) \
                        else type(error).__name__
                    if isinstance(error, ServerTimeoutError) and not isinstance(error, ConnectionTimeoutError):
                        if stop_on_timeout or self.__orangebeard_is_gone():
                            self.__stop_reporting('Orangebeard does not answer')
                            return None
                        if method == 'POST':  # may have been processed: sending it again could report it twice
                            print(f'Orangebeard did not answer in time: {uri}')
                            return None
        self.__stop_reporting(f'Failed to communicate with Orangebeard after {retry_count} attempts')
        return None

    def __orangebeard_is_gone(self) -> bool:
        """Count a request that was not answered."""
        if self.__timeouts_in_a_row == 0:
            self.__first_timeout = time.monotonic()
        self.__timeouts_in_a_row += 1
        return self.__timeouts_in_a_row >= self._MAX_TIMEOUTS \
            and time.monotonic() - self.__first_timeout >= 2 * self._READ_TIMEOUT

    def __stop_reporting(self, reason: str) -> None:
        if self.__connection_with_orangebeard_is_valid:
            self.__connection_with_orangebeard_is_valid = False
            print(f'{reason}. Reporting is stopped.')

    async def __exec_start_test_run(self, start_test_run: StartTestRun, temp_uuid: UUID, direct=False) -> None:
        response = await self.__make_api_request(
            'POST',
            f'listener/v3/{self.__project_name}/test-run/start',
            start_test_run,
            stop_on_timeout=True  # nothing can be reported without a run
        )
        actual_uuid = response if response else None
        if actual_uuid is None:
            self.__start_failure_reason = self.__last_failure_reason or 'The run was not started'
        self.__uuid_mapping[temp_uuid] = actual_uuid
        self.__call_events[temp_uuid].set()

        if direct is True:
            await self.__client.close()

    async def __exec_get_test_run_state(self, test_run_uuid: str | UUID) -> TestRunState | None:
        try:
            return await asyncio.wait_for(self.__request_test_run_state(test_run_uuid), self._STATE_TIMEOUT)
        except Exception:  # deadline, no access, unreadable body, unknown state, ...: no usable answer
            return None

    async def __request_test_run_state(self, test_run_uuid: str | UUID) -> TestRunState:
        """Does not use __make_api_request: that disables reporting when all attempts fail."""
        await self.__ensure_client()
        uri = f"listener/v3/{self.__project_name}/test-run/state/{quote(str(test_run_uuid), safe='')}"
        delay = self._STATE_RETRY_DELAY
        while True:  # until the deadline of the caller
            try:
                async with self.__client.get(uri) as response:
                    return TestRunState(json.loads(await response.text())['state'])
            except ClientResponseError as error:
                if error.status < 500 and error.status not in (408, 429):
                    raise
            except ClientError:
                pass  # connection problem: worth a retry
            await asyncio.sleep(delay)
            delay *= 2

    async def __exec_start_announced_test_run(self, test_run_uuid: UUID) -> None:
        await self.__make_api_request(
            'PUT',
            f'listener/v3/{self.__project_name}/test-run/start/{test_run_uuid}'
        )
        self.__uuid_mapping[test_run_uuid] = test_run_uuid
        self.__call_events[test_run_uuid].set()

    async def __exec_finish_test_run(self, test_run_uuid: UUID, finish_test_run: FinishTestRun,
                                     direct=False) -> FinishTestRunResult | None:
        print(f'Waiting for {len(self.__call_events.values()) + 1} Orangebeard events to finish...')

        for event in list(self.__call_events.values()):
            await event.wait()
        await self.__exec_flush_logs()

        if direct is True:
            real_test_run_uuid = test_run_uuid
        else:
            real_test_run_uuid = await self.__get_real_uuid(test_run_uuid)

        result = None
        if self.__external_run_lifecycle is False:
            if real_test_run_uuid is None:
                result = self.__record_run_not_started()
            else:
                response = await self.__make_api_request(
                    'PUT',
                    f'listener/v3/{self.__project_name}/test-run/finish/{real_test_run_uuid}',
                    finish_test_run
                )
                result = self.__finish_result(real_test_run_uuid, response)
                print(f'Done. Orangebeard Report: {self.__endpoint}p/{self.__project_name}/test-results')
        else:
            print('Done. Remember to finish run using CLI!')

        await self.__ensure_client()
        await self.__client.close()
        return result

    def __finish_result(self, test_run_uuid, response) -> FinishTestRunResult:
        result = FinishTestRunResult.from_response(test_run_uuid, response, self.__endpoint, self.__project_name)
        if not self.__connection_with_orangebeard_is_valid:
            # the finish failed: nothing to report, and no line for it
            return FinishTestRunResult(test_run_uuid, None, FinishTestRunStatus.UNKNOWN, None)
        if result.recorded:
            if result.url is not None:
                print(f'Orangebeard: test run {result.test_run_id} recorded: {result.url}')
            else:
                print(f'Orangebeard: test run {result.test_run_uuid} recorded ({result.status.value})')
        elif result.status == FinishTestRunStatus.NOT_FOUND:
            print(f'Orangebeard: WARNING test run {result.test_run_uuid} is not known by Orangebeard; '
                  f'its results were not recorded')
        append_run_info(result, self.__project_name, self.__endpoint.rstrip('/'))
        return result

    def __record_run_not_started(self) -> FinishTestRunResult:
        reason = self.__start_failure_reason or 'The run was not started'
        result = FinishTestRunResult(None, None, FinishTestRunStatus.NOT_STARTED, None)
        print(f'Orangebeard: WARNING the test run was not started, so it is not recorded ({reason})')
        append_run_info(result, self.__project_name, self.__endpoint.rstrip('/'), reason)
        return result

    async def __exec_start_suite(self, start_suite: StartSuite, suite_temp_ids: list[UUID],
                                 parent_event: Event) -> None:
        await parent_event.wait()

        start_suite.testRunUUID = await self.__get_real_uuid(start_suite.testRunUUID)
        if start_suite.parentSuiteUUID is not None:
            start_suite.parentSuiteUUID = await self.__get_real_uuid(start_suite.parentSuiteUUID)

        suites: list[Suite] = await self.__make_api_request(
            'POST',
            f'listener/v3/{self.__project_name}/suite/start',
            start_suite
        )

        actual_uuids = [suite['suiteUUID'] for suite in suites]
        for i, temp_uuid in enumerate(suite_temp_ids):
            self.__uuid_mapping[temp_uuid] = actual_uuids[i]
            self.__call_events[temp_uuid].set()

    async def __exec_start_test(self, start_test: StartTest, temp_uuid: UUID, parent_event: Event) -> None:
        await parent_event.wait()
        start_test.testRunUUID = await self.__get_real_uuid(start_test.testRunUUID)
        start_test.suiteUUID = await self.__get_real_uuid(start_test.suiteUUID)

        response = await self.__make_api_request(
            'POST',
            f'listener/v3/{self.__project_name}/test/start',
            start_test
        )
        actual_uuid = response if response else None
        self.__uuid_mapping[temp_uuid] = actual_uuid
        self.__call_events[temp_uuid].set()

    async def __exec_finish_test(self, test_uuid: UUID, finish_test: FinishTest, temp_uuid: UUID,
                                 parent_event: Event) -> None:
        await parent_event.wait()
        await self.__exec_flush_logs()  # logs of a test are sent before the test itself is finished
        test_uuid = await self.__get_real_uuid(test_uuid)
        finish_test.testRunUUID = await self.__get_real_uuid(finish_test.testRunUUID)

        await self.__make_api_request(
            'PUT',
            f'listener/v3/{self.__project_name}/test/finish/{test_uuid}',
            finish_test
        )
        self.__call_events[temp_uuid].set()

    async def __exec_start_step(self, start_step: StartStep, temp_uuid: UUID, parent_event: Event) -> None:
        await parent_event.wait()
        start_step.testRunUUID = await self.__get_real_uuid(start_step.testRunUUID)
        start_step.testUUID = await self.__get_real_uuid(start_step.testUUID)
        if start_step.parentStepUUID is not None:
            start_step.parentStepUUID = await self.__get_real_uuid(start_step.parentStepUUID)

        response = await self.__make_api_request(
            'POST',
            f'listener/v3/{self.__project_name}/step/start',
            start_step
        )

        actual_uuid = response if response else None
        self.__uuid_mapping[temp_uuid] = actual_uuid
        self.__call_events[temp_uuid].set()

    async def __exec_finish_step(self, step_uuid: UUID, finish_step: FinishStep, temp_uuid: UUID,
                                 parent_event: Event) -> None:
        await parent_event.wait()
        step_uuid = await self.__get_real_uuid(step_uuid)
        finish_step.testRunUUID = await self.__get_real_uuid(finish_step.testRunUUID)

        await self.__make_api_request(
            'PUT',
            f'listener/v3/{self.__project_name}/step/finish/{step_uuid}',
            finish_step
        )
        self.__call_events[temp_uuid].set()

    async def __exec_log(self, log: Log, temp_uuid: UUID, parent_event: Event) -> None:
        await parent_event.wait()
        if log.message.strip() == '':
            log.message = '_empty_'
        log.testRunUUID = await self.__get_real_uuid(log.testRunUUID)
        log.testUUID = await self.__get_real_uuid(log.testUUID)
        log.stepUUID = await self.__get_real_uuid(log.stepUUID) if log.stepUUID is not None else None

        response = await self.__make_api_request(
            'POST',
            f'listener/v3/{self.__project_name}/log',
            log
        )

        actual_uuid = response if response else None
        self.__uuid_mapping[temp_uuid] = actual_uuid
        self.__call_events[temp_uuid].set()

    async def __exec_log_batch(self, log: Log, parent_event: Event) -> None:
        await parent_event.wait()
        if log.message.strip() == '':
            log.message = '_empty_'
        log.testRunUUID = await self.__get_real_uuid(log.testRunUUID)
        log.testUUID = await self.__get_real_uuid(log.testUUID)
        log.stepUUID = await self.__get_real_uuid(log.stepUUID) if log.stepUUID is not None else None

        self.__log_buffer.append(log)
        if len(self.__log_buffer) >= self.__log_batch_size:
            await self.__exec_flush_logs()
        elif self.__log_flush_task is None or self.__log_flush_task.done():
            self.__log_flush_task = asyncio.ensure_future(self.__flush_logs_later())

    async def __flush_logs_later(self) -> None:
        await asyncio.sleep(self.__log_batch_interval)
        await self.__exec_flush_logs()

    async def __exec_flush_logs(self) -> None:
        if not self.__log_buffer:
            return
        logs, self.__log_buffer = self.__log_buffer, []
        await self.__make_api_request(
            'POST',
            f'listener/v3/{self.__project_name}/log/batch',
            _JsonList(logs)
        )

    async def __exec_send_attachment(self, attachment: Attachment, temp_uuid: UUID, parent_event: Event) -> None:
        await parent_event.wait()
        attachment.AttachmentMetaData.testRunUUID = await self.__get_real_uuid(
            attachment.AttachmentMetaData.testRunUUID)
        attachment.AttachmentMetaData.testUUID = await self.__get_real_uuid(attachment.AttachmentMetaData.testUUID)
        if attachment.AttachmentMetaData.stepUUID is not None:
            attachment.AttachmentMetaData.stepUUID = await self.__get_real_uuid(attachment.AttachmentMetaData.stepUUID)
        attachment.AttachmentMetaData.logUUID = await self.__get_real_uuid(attachment.AttachmentMetaData.logUUID)

        if self.__connection_with_orangebeard_is_valid:
            boundary = f"boundary_{uuid.uuid4().hex}"
            multipart_message = aiohttp.MultipartWriter('form-data', boundary=boundary)

            multipart_message.append(
                attachment.AttachmentMetaData.to_json(),
                MappingProxyType({'Content-Disposition': 'form-data; name="json"', 'Content-Type': 'application/json'})
            )
            multipart_message.append(
                attachment.AttachmentFile.content,
                MappingProxyType({
                    'Content-Disposition': f'form-data; name="attachment"; filename="{attachment.AttachmentFile.name}"',
                    'Content-Type': attachment.AttachmentFile.contentType
                })
            )

            headers = {
                'Authorization': f'Bearer {str(self.__access_token)}',
                'Content-Type': f'multipart/form-data; boundary={boundary}'
            }

            uri = f'listener/v3/{self.__project_name}/attachment'
            response_text = await self.__send('POST', uri, lambda response: response.text(), 4,
                                              self._ATTACHMENT_TIMEOUT, data=multipart_message, headers=headers)
            self.__uuid_mapping[temp_uuid] = response_text if response_text else None

    async def __get_real_uuid(self, temp_uuid: UUID) -> UUID | None:
        for _ in range(3):  # Retry up to 3 times, avoid None value on sporadic race condition between event set and value write
            if temp_uuid in self.__uuid_mapping and self.__uuid_mapping[temp_uuid] is not None:
                return self.__uuid_mapping[temp_uuid]
            await asyncio.sleep(0.05)  #50ms
        return None

    @property
    def call_events(self):
        return self.__call_events

    @property
    def uuid_mapping(self):
        return self.__uuid_mapping
