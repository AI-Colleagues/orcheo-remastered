# Production rollout, 2026-12-26

The full `main` release `46e661e70dbb1d14a0f0f01139c5c7c88a89f50e` was installed on the production host.
The previous `b885c69+db-permissions-c05ef76` installation remains at
`/opt/orcheo-before-46e661e`. The active `/opt/orcheo` link points to
`/opt/orcheo-release-46e661e`. Previous systemd units are saved alongside the
release as root-readable `*.service.previous` files.

The owner approved loading Ubuntu's packaged `bwrap-userns-restrict`
AppArmor profile. The profile was installed and loaded, and the service
account's bubblewrap test passed. The profile applies to `/usr/bin/bwrap`
host-wide. Global user-namespace restrictions were left enabled.

Execution was paused with no running or queued runs. The worker and API were
stopped, the release and systemd units were switched, and migration completed
at schema version 6. The API restarted and the runtime check passed its
contract tests for six revisions with none blocked. Doctor reported 18 passes,
zero failures, two warnings and one skip, with all four recipe heads ready.
Execution resumed and the worker started. Both services were running with zero
restarts at verification time. The public and loopback console returned HTTP
200.

The browser warning `BROWSER_SANDBOX_UNAVAILABLE` remains. Chromium runs
inside bubblewrap without its own nested sandbox. The owner previously waived
the independent-volume requirement, so `STATE_VOLUME_NOT_INDEPENDENT` also
remains.
