# Linux browser verification

The candidate was tested on a disposable Ubuntu 24.04 arm64 OrbStack
machine with systemd, cgroup v2, PostgreSQL 17, bubblewrap and the pinned
Playwright Chromium. The API and worker used the supplied systemd units.
The production host was used only for the read-only doctor and AppArmor
status checks.

| Check | Result |
| --- | --- |
| Production doctor | Reported `BROWSER_SANDBOX_UNAVAILABLE` and the previously accepted `STATE_VOLUME_NOT_INDEPENDENT` warning. AppArmor was enabled, user-namespace restriction was 1, and the bwrap profiles were enforcing. This checked the installed production release. |
| Sandbox refusal | The lab's normal probe passed. Adding `--unshare-user --disable-userns` to bubblewrap made doctor report `BROWSER_SANDBOX_UNAVAILABLE`. The lab kernel has no AppArmor; the production check covered the AppArmor host. |
| Request filter | Eight Chromium regression cases passed, including POSTs during page unload, worker requests, WebSockets and page cleanup. These used local test sites in a limited systemd test unit. |
| Worker batch | Eight runs read 24 pages from the public example domains. The sampled peak was 400,039,936 bytes and 126 tasks. Each run returned to one idle worker task. |
| Memory limit | A page allocated memory until the worker cgroup recorded one OOM kill. The page returned `script_failed` with its process ended. The worker kept the same PID and had zero restarts. A subsequent read succeeded. The lab disabled swap for this worker to make the limit reproducible. |
| API runtime check | With the worker stopped and execution paused, `orcheo runtime check` passed inside the API unit with no blocked revisions. Execution was resumed. |
| First start | The first probe after restarting the OrbStack machine took 0.377 seconds, including startup and shutdown, and passed the 30-second start deadline. OrbStack shares a kernel and host cache, so this does not establish a cold kernel-boot measurement. |

## Reproduction

Use an isolated Linux host with the operator guide's systemd units and a
fresh workspace named `browserlab`. Load its environment securely as the
service account. Publish the fixture-checked recipes with
`project/checks/linux_browser.py prepare`, then pause execution, stop the
worker, run `orcheo runtime check`, resume execution and start the worker.
The script defaults to `orcheo-worker@browserlab.service` and stores revision
references in `/tmp/orcheo-browser-lab-state.json`.

```sh
python project/checks/linux_browser.py sandbox
python project/checks/linux_browser.py prepare
python project/checks/linux_browser.py run --kind batch --repeat 8
sudo systemctl set-property --runtime orcheo-worker@browserlab.service MemorySwapMax=0
python project/checks/linux_browser.py run --kind oom --allow-oom
python project/checks/linux_browser.py run --kind read
```

The OOM action deliberately exhausts the lab worker's 2 GB cgroup. Run it
only in an isolated test environment. The script checks the unit's limit,
OOM policy and workspace name before submitting the stress recipe.

To measure the first start, restart an isolated Linux host and run the
following before any browser probes. The command includes shutdown time.

```sh
sudo systemd-run --wait --pipe --collect -p User=orcheo -p MemoryMax=2G -p TasksMax=512 -p NoNewPrivileges=yes /opt/orcheo/.venv/bin/python -c 'import time; from orcheo import bundled; t=time.monotonic(); result=bundled.probe(); print(round(time.monotonic()-t, 3), result)'
```
