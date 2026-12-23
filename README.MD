<h1 align="center">
  <a href="https://github.com/orangebeard-io/python-client">
    <img src="https://raw.githubusercontent.com/orangebeard-io/python-client/master/.github/logo.svg" alt="Orangebeard.io Python Client" height="200">
  </a>
  <br>Orangebeard.io Python Client<br>
</h1>

<h4 align="center">Orangebeard Python client for Python based Orangebeard Listeners.</h4>

<div align="center">
  <h4>
    <a href="https://orangebeard.io">Orangebeard</a> |
    <a href="#installation">Installation</a>
  </h4>
</div>

## Finish result and run info

`finish_test_run` returns what Orangebeard knows about the run (`test_run_uuid`, `test_run_id`, `status`, `url`).

| status | meaning |
|---|---|
| `ACCEPTED` | the run is known and will be finished (not "finished" yet) |
| `QUEUED` | the start is still being processed; unconfirmed |
| `ALREADY_FINISHED` | the run was finished earlier (remembered for 24h) |
| `NOT_FOUND` | Orangebeard does not know this run; nothing was recorded |
| `NOT_STARTED` | client side: the run could not be started, so there was nothing to finish |
| `UNKNOWN` | no usable answer (older server, unreadable body, unknown status, finish skipped) |

The client prints `Orangebeard: test run <id> recorded: <url>`, or a warning for `NOT_FOUND`. Reporting never raises.

When the environment variable `ORANGEBEARD_RUN_INFO_FILE` is set, one JSON line per run is appended to that file, for a later pipeline step:

```json
{"testRunUUID":"…","testRunId":1234,"status":"ACCEPTED","url":"https://app.orangebeard.io/tenant/p/project/test-results/1234","project":"project","endpoint":"https://app.orangebeard.io/tenant"}
```

A run that could not be started gets `"testRunUUID":null,"status":"NOT_STARTED"` and a `reason`.

## Checking a run before reporting to it

`get_test_run_state(test_run_uuid)` tells whether a run that was started elsewhere is still open: `RUNNING`, `FINISHED`, `PROCESSED` (finished in the last 24 hours and stored) or `UNKNOWN`. It returns `None` when there is no usable answer, for example from an older Orangebeard installation. It waits at most 10 seconds and never raises.

## Installation

### Install the pip package

Note: this client should be used as a dependency in listener projects

`pip install orangebeard-client`

## CLI
The python client comes with a simple command line utility `orangebeard-cli`. This utility can be used
to start and finish test runs outside a listener's lifecycle. Mainly useful to report parrallel executions
to the same Orangebeard test run. 

Usage:
```commandline
usage: Orangebeard CommandLine Utility [-h] [-e ENDPOINT] [-t ACCESSTOKEN] [-p PROJECT] -x {start,finish} [-s TESTSET] [-d DESCRIPTION] [-id TESTRUNUUID]

CLI to start or finish a test run

options:
  -h, --help            show this help message and exit
  -e ENDPOINT, --endpoint ENDPOINT
                        Your Orangebeard endpoint
  -t ACCESSTOKEN, --accessToken ACCESSTOKEN
                        Your Orangebeard Access Token
  -p PROJECT, --project PROJECT
                        Orangebeard Project Name
  -x {start,finish}, --cmd {start,finish}
                        Command to execute
  -s TESTSET, --testset TESTSET
                        The testset name
  -d DESCRIPTION, --description DESCRIPTION
                        The test run description (optional)
  -a ATTRIBUTES, --attributes ATTRIBUTES
                        Test run attributes (optional)
  -id TESTRUNUUID, --testRunUuid TESTRUNUUID
                        The UUID of the test run to finish, required for finish
```

Example (Robotframework using pabot):
```shell
#!/bin/bash
testrunUuid=$(orangebeard-cli -x start -a "myTag;commitUrl:https://github.com/prj")
pabot --listener orangebeard_robotframework.listener  --variable orangebeard_testrun:"$testrunUuid"  .
orangebeard-cli -x finish -id $testrunUuid
```
