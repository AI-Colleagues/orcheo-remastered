# Private MVP operator guide

The default API port is 5230. Existing workspaces with an explicit
`ORCHEO_PORT` retain that setting. Before upgrading a workspace that relied
on the old implicit port 8745, set `ORCHEO_PORT=8745` in its environment
file if you need to keep its existing listener and proxy configuration.

Upgrading to schema 14 permanently deletes what earlier releases only hid:
the revisions, runs and events of deleted workflows, revoked workspace
secrets, and removed connections that hold no sign-in. Request keys of the
deleted runs are kept, so they can't be used again. The migration doesn't ask
first, and only a backup brings this data back. The managed upgrade takes a
verified backup before it migrates; before a manual upgrade, take your own.

## Shared workspaces

New installations use `ORCHEO_SHARED_WORKSPACES=1`. One API, worker and
Beat serve all workspaces in the configured database using one environment
file, state directory, encryption key and public URL. The root console opens
the bootstrap workspace. After signing in, use the Workspace page to create
or switch workspaces. Each workspace has its own grants and history files.
Email users may need to sign in again after switching.

Any person signed in by email can create a workspace and becomes its administrator.
An API key needs administer access to create a workspace. Its permissions
remain limited to the key's scope in the new workspace.
Set `ORCHEO_ALLOW_WORKSPACE_CREATION=0` to restrict the deployment to
existing workspaces. Agents using OAuth cannot create workspaces.

Workspace URLs use `https://YOUR-PUBLIC-HOST/w/WORKSPACE/ui/` and
`https://YOUR-PUBLIC-HOST/w/WORKSPACE/mcp`. CLI clients can select a workspace
with `ORCHEO_URL=https://YOUR-PUBLIC-HOST/w/WORKSPACE` and a token granted
in that workspace. For a local API, setting `ORCHEO_SHARED_WORKSPACES=1` and
`ORCHEO_WORKSPACE=WORKSPACE` also selects the workspace unless `ORCHEO_URL`
is set. Configure reverse proxies to forward the full path,
including the OAuth well-known endpoints. Remote providers may require
registration of each workspace's callback URL.

Existing installations retain their current mode until configured. To switch
an installation to shared mode, stop the old workspace workers and Beats
before enabling the setting. The shared deployment must have access to the
same database, state files and encryption keys used by the workspaces it
serves. Workspaces in separate databases or using different keys require a
separate migration. Back up the database and state first, then set
`ORCHEO_SHARED_WORKSPACES=1` in the environment for the one API, worker and
Beat instance. Stop the other workspace API units and route clients to
`/w/WORKSPACE/`. Resume execution only after checking workspace access and
runtime compatibility. Do not run legacy and shared workers against the
same workspaces.

The API keeps 128 workspaces loaded. While all of them are serving requests, a
request for another gets `503` with `SERVICE_BUSY`; the sender can retry.

The managed upgrade controls the default workspace only. If the database
contains additional workspaces, it stops before switching releases. One
created while the upgrade is starting can stop it with the release unchanged,
the default workspace paused, the services stopped and the upgrade journal
kept, so that `upgrade --resume` keeps refusing; start the API again and
upgrade manually.

To upgrade more than one workspace, coordinate all of them by hand. Back up
the database and state, prevent new workspace creation, pause each workspace
using its administrator grant, and wait for every running operation to
finish. Stop the shared Beat, worker and API before switching the release.
Run `orcheo migrate` with
`ORCHEO_WORKSPACE` set to each workspace in turn. Start the API, run
`orcheo runtime check` for each paused workspace using its administrator
token and workspace URL, and resume only the workspaces that were previously
active. Start the shared worker and Beat after the checks pass. Keep failed
workspaces paused for recovery.

In shared mode, server registration pauses and drains the selected workspace
while leaving the shared worker running. Runtime verification still requires
the workspace's execution slot.

## Local development launcher

The launcher runs the API, worker and Beat from the checkout and watches
`src/orcheo`. Console edits restart the API and refresh open console tabs.
Other package changes restart all selected services. The browser refresh
reloads the page, so unsaved form edits can be lost.

Use a disposable development database and Redis instance. Start the launcher
in a terminal with `uv run --locked scripts/dev.py`. On first use it prompts
for the PostgreSQL session URL, a hidden password and the state directory.
It also prompts for the browser-facing public URL if
`ORCHEO_PUBLIC_URL` is unset, and saves it to the selected environment file.
Use the origin where the console is opened, such as
`http://localhost:5230` for local development. HTTPS is required off loopback.
It generates keys and an operator token for a new database, saves settings
to a private `.env`, and asks before migrating and initializing the workspace.
For an existing database it requests the existing payload key and, when
applicable, workspace token. Preserve the existing state directory and keys.
The launcher does not provision PostgreSQL or Redis.

Alternatively, copy `.env.example` to `.env`, run `chmod 600 .env`, and
configure `ORCHEO_DSN`, `ORCHEO_STATE_DIR`, `ORCHEO_PAYLOAD_KEY` and
`ORCHEO_TOKEN` yourself. Generate a Fernet key and a random token of at least
32 characters for a new workspace. See
[`workspace.env.example`](workspace.env.example) for additional settings. Set
`ORCHEO_BROKER_URL` if Redis is not at the default
`redis://127.0.0.1:6379/0`. Use a private state directory. Keep alternate
environment files outside the checkout with restricted permissions.

The launcher reads `.env` from the repository root when present. Use
`--env-file /path/to/dev.env` to select another file. Shell environment
variables take precedence. The file accepts assignments, comments and quoted
values without shell expansion. Keep it private and out of Git. For unattended
launches, provide a complete configuration and an initialized workspace.
Restart the launcher after changing the file to apply its new settings.

Interactive launches offer SMTP configuration when it is not already set or
when its credentials are incomplete. Anonymous relays can skip credentials.
The wizard saves settings to the selected environment file and hides the
password during entry. Complete SMTP settings are reused on subsequent
launches. Edit the environment file to change them. For an existing
workspace, enabling SMTP also asks for the operator's email and adds it to
the grant associated with `ORCHEO_TOKEN`.

From the repository root, load the same environment for CLI commands and
initialize the database once for the bootstrap workspace.

```sh
uv sync --locked
set -a
. ./.env
set +a
uv run --locked orcheo migrate
uv run --locked orcheo init --actor operator
```

When `ORCHEO_PROFILES` is unset, the launcher creates a private
`.orcheo-dev/profiles.toml` and passes it to the API and worker. Local
server registration must use the same file. An explicitly configured path
is retained. Restart the launcher to apply a changed path.

The launcher selects the local development runtime on macOS and Linux.
It enables shared workspaces by default. Set `ORCHEO_SHARED_WORKSPACES=0`
to use the single workspace mode.
It runs local stdio servers directly on the host and skips cgroup enforcement
and filesystem sandboxing. Use trusted commands and a disposable workspace.
Remote calls remain enabled. Run the runtime check with execution paused
and the worker stopped if the workspace needs it.

```sh
uv run --locked scripts/dev.py
```

Open `http://localhost:5230/ui/` or the port configured by `ORCHEO_PORT`.
Sign in with `ORCHEO_TOKEN` from the private environment file. To launch only selected services, pass
`--services api`, or for example `--services api worker`. Press Ctrl-C to
stop the launcher. For a confined worker, run the
[systemd worker unit](orcheo-worker@.service) separately and exclude the
worker from the launcher.

Development profiles use the normal `command`, artifact digests and tool
contracts. They do not need `synthetic = true`. Commands must use paths
available on the host, since sandbox mounts such as `/exports` are absent.
For discovery on macOS, use `orcheo servers discover PROFILE --development`.
This selects the checkout registry before the system registry; an explicit
`ORCHEO_PROFILES` path still takes precedence. Doctor checks the explicit path
or the system registry, so set `ORCHEO_PROFILES` to check a development registry.
Custom profile contract tests require a disposable `offlineTestCommand` or
`testCommand` in development. These commands run without a sandbox, so point
them at disposable resources. The launcher retains build checks, tool
fingerprints, permissions and write approvals. The legacy `--synthetic`
launcher option remains available for controlled test profiles.

Restarts can interrupt active runs. Review run outcomes using the
[interrupted run guidance](#interrupted-runs-backups-and-restoration).
The launcher allows up to 30 seconds for shutdown before killing remaining
processes in the service groups. If a service exits, the launcher reports
it and tries again on the next relevant source change. Restart the launcher
after changing environment variables or dependencies.

## Quick deployment

The deployment helper manages one default workspace on Ubuntu 24.04 with
systemd. It installs a PostgreSQL client matching the server and supports local PostgreSQL or a hosted Supabase
database. It installs a local Redis broker for a new workspace. The
[manual installation](#installation) and [runtime updates](#runtime-and-server-updates)
sections cover custom units and multiple workspaces.

The installer creates the state directory on the system disk by default.
Provision the trusted bootstrap before installing or adopting an installation.
It also creates `/etc/orcheo/profiles.toml` and sets `ORCHEO_PROFILES` in the
service environment for local servers. Existing installations retain their
configured registry, including an explicit JSON path. Host CLI discovery
prefers `/etc/orcheo/profiles.toml` and falls back to
`/etc/orcheo/profiles.json` when the TOML file is absent. The managed `uv` executable is at
`/opt/orcheo-tools/uv/bin/uv`.

Before starting, confirm:

- An administrator has independently reviewed and verified the full bootstrap
  commit SHA and root ownership, as described below.
- Root can read the pinned bootstrap repository; the deployment user can read
  a separate checkout and its reviewed `origin/main` release.
- A PostgreSQL session URL and password are available, or a Supabase project
  has been prepared with the [required permissions](#hosted-databases).
- You can reach the host over SSH for first login, or have a TLS proxy and
  matching public URL ready. Arrange privileged access to the generated operator
  token through your approved secret management process.

### Ubuntu sandbox prerequisites

The installer checks Bubblewrap as the `orcheo` account after installing
packages and before staging the release. If it reports `sandbox-preflight`,
check the host's user namespace and AppArmor policy. Ubuntu 24.04 can require
an AppArmor profile for `/usr/bin/bwrap`. The `apparmor-profiles` package
provides `bwrap-userns-restrict` under `/usr/share/apparmor/extra-profiles`.
Review the profile and any existing local policy before installing it. It applies
to all uses of `/usr/bin/bwrap` on the host. On a host where that policy is
appropriate and no local profile is already installed, run

```sh
sudo apt-get install -y apparmor-profiles
sudo install -m 0644 /usr/share/apparmor/extra-profiles/bwrap-userns-restrict /etc/apparmor.d/bwrap-userns-restrict
sudo apparmor_parser -r /etc/apparmor.d/bwrap-userns-restrict
```

Retry the installer after correcting the host policy. The installer does not
change AppArmor settings or disable the host's namespace restrictions.

### Provision the trusted bootstrap

An administrator must independently review the official
`AI-Colleagues/orcheo-remastered` repository and approve a full 40-character
commit SHA containing the deployment helper. Obtain that SHA through your
trusted review or release process and compare it with the commit shown in
the official repository. Do not copy a SHA from an unverified message.
The bootstrap runs with root privileges, so review its imports and all
changes in the pinned commit before approval.

Install Git and system Python from Ubuntu's package repositories. For a
private repository, provision a dedicated **read-only** GitHub deploy key for
this repository to root through your secure administrative process. Store
the private key at `/root/.ssh/orcheo-bootstrap-readonly` with mode 0600,
and the root-owned `/root/.ssh` directory with mode 0700. Install the
independently verified GitHub SSH host key in root's
`/root/.ssh/known_hosts` with mode 0600. Verify the host key fingerprint
against [GitHub's published fingerprints](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/githubs-ssh-key-fingerprints) through a trusted channel. Do not
copy a deployment user's SSH agent or private key into root's account.
For a public repository, use the HTTPS URL instead and omit the SSH key and
`GIT_SSH_COMMAND` setting below.

Run the following in a root Bash shell started with `sudo -i`. The commands
assume a fresh host with no existing `/opt/orcheo-bootstrap`. Stop and
inspect an existing directory before replacing it. The root-owned
`/opt` and its ancestors must be unwritable by other users.

```bash
apt update
apt install -y git python3 openssh-client
umask 022
stat -c '%U %a %n' / /opt
test -z "$(find / /opt -maxdepth 0 \( ! -user root -o -perm /022 -o -type l \) -print)" || exit 1
test ! -e /opt/orcheo-bootstrap && test ! -L /opt/orcheo-bootstrap || exit 1
read -r -p 'Approved full commit SHA: ' BOOTSTRAP_SHA
[[ "$BOOTSTRAP_SHA" =~ ^[0-9a-f]{40}$ ]] || exit 1
bootstrap_git() {
  env -i HOME=/root PATH=/usr/bin:/bin \
    GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null \
    GIT_SSH_COMMAND='ssh -i /root/.ssh/orcheo-bootstrap-readonly -o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=yes' \
    git -c core.hooksPath=/dev/null "$@"
}
bootstrap_git clone --no-checkout git@github.com:AI-Colleagues/orcheo-remastered.git /opt/orcheo-bootstrap || exit 1
actual=$(bootstrap_git -C /opt/orcheo-bootstrap rev-parse --verify "${BOOTSTRAP_SHA}^{commit}") || exit 1
test "$actual" = "$BOOTSTRAP_SHA" || exit 1
bootstrap_git -C /opt/orcheo-bootstrap checkout --detach "$BOOTSTRAP_SHA" || exit 1
test "$(bootstrap_git -C /opt/orcheo-bootstrap rev-parse HEAD)" = "$BOOTSTRAP_SHA" || exit 1
test -z "$(find /opt/orcheo-bootstrap \( ! -user root -o -perm /022 \) -print)" || exit 1
```

The ownership checks must succeed. Verify the displayed ownership and
permissions of `/` and `/opt` are root-owned and lack group or other write
permission before proceeding. The bootstrap includes
`deploy/orcheo-deploy.py` and `src/orcheo/`. Keep the checkout root-owned
and unwritable by other users. For public HTTPS, change the clone URL to
`https://github.com/AI-Colleagues/orcheo-remastered.git` and remove the
`GIT_SSH_COMMAND` assignment from `bootstrap_git`.

Exit the root shell. As the unprivileged deployment user, clone a separate
checkout with that user's GitHub access. The helper fetches
`origin/main` as this user during installation and upgrades, so ensure
`main` contains the reviewed deployment release. Check its current SHA
against the approved release before running the installer. The bootstrap
SHA controls the privileged helper, while the fetched main revision controls
the application release. The helper fetches again during installation. Keep
the approved main revision stable during this operation.

```bash
git clone git@github.com:AI-Colleagues/orcheo-remastered.git ~/orcheo-src || exit 1
read -r -p 'Approved main release SHA: ' RELEASE_SHA
test "$(git -C ~/orcheo-src rev-parse origin/main)" = "$RELEASE_SHA" || exit 1
sudo /usr/bin/python3 -I /opt/orcheo-bootstrap/deploy/orcheo-deploy.py \
  install --source "$HOME/orcheo-src" --deploy-user "$(id -un)"
```

Never invoke a deployment script from the user-writable checkout as root.
Use the isolated system Python command above. If the deployment user's
GitHub access requires an SSH agent, see the agent guidance below.

Use `--source /path/to/checkout` to select another deployment checkout and
`--state-dir /path/to/workspace` to choose
another state directory. The state directory stores Orcheo's history head
and lock files. Keep it on persistent storage. The parent directory must be
owned by root and unwritable by other users. Protect state and database backups
against shared disk or host failure and verify consistency during restoration.

The installer asks for a PostgreSQL session URL and password, then offers
SMTP configuration for email sign-in. If enabled, enter the SMTP host,
TLS mode, port, sender and optional username and password. The password
is entered without echo. The installer also asks for the initial
administrator's email address so they can sign in. Skipping SMTP leaves
token sign-in available.
For Supabase,
use the direct or session pooler URL on port 5432, for example
`postgresql://postgres.PROJECT_REF@REGION.pooler.supabase.com:5432/postgres`.
Enter the password at the hidden prompt. The helper adds TLS verification
for remote connections. See [Hosted databases](#hosted-databases) for role
permissions and API access restrictions. The installer does not create a
Supabase project or configure its permissions.

The installer prompts for the browser-facing public URL, defaulting to
`http://localhost:5230` for an SSH tunnel. Use
`--public-url https://orcheo.example.com` to supply it without a prompt when
a TLS reverse proxy is configured. The
helper generates the operator token and encryption keys in
`/etc/orcheo/default.env`. Keep that file and the keys secure. Configure
email sign-in or the reverse proxy using the sections below when needed.
The helper does not configure a public proxy.

After installation, open the console through a tunnel:

```sh
ssh -L 5230:127.0.0.1:5230 USER@HOST
```

Open `http://localhost:5230/ui/`, or open `https://YOUR-PUBLIC-HOST/ui/` if
you configured the public URL and proxy. Retrieve only `ORCHEO_TOKEN` from
the protected configuration through your privileged secret management process
and enter it in the console sign-in form. Keep tokens out of shell commands,
logs and shared terminals. Verify with `sudo orcheo-deploy status` and
`sudo orcheo-deploy doctor`.

The state directory may share the system or application filesystem. Local
PostgreSQL and hosted Supabase are supported. Upgrades retain the configured
state path, keys and history. The service account needs write and traversal
access to the state directory; the installer creates it with mode 0700.
Supply an absolute `--state-dir` path. Doctor and upgrade preflight reject
group or other write access. Before upgrading, remove that access with
`chmod go-w /path/to/workspace` and ensure the service account retains write
and traversal access.

### Uninstall the managed installation

This permanently removes the selected host files, including protected
configuration and its keys. Back up the database, independent state and keys
securely first. Losing the keys can make stored payloads and credentials
unrecoverable. The command checks workspace IDs in PostgreSQL after stopping
the managed services. It never drops databases or roles. It leaves Redis, system packages, uv, the bootstrap, source checkouts and
unselected backups in place.

Preview the paths before confirming:

```sh
# Substitute the verified active state directory if it differs.
sudo orcheo-deploy uninstall --state-dir /var/lib/orcheo-state/workspace
# Set DIGEST to the digest returned by the preview after reviewing its paths.
sudo orcheo-deploy uninstall --state-dir /var/lib/orcheo-state/workspace --confirm "$DIGEST"
```

New installations record the state directory. Verify the active path and
supply it with `--state-dir /absolute/path` for both preview and confirmation.
The helper refuses a missing or mismatched path for a recorded installation,
except for a verified pending installation whose state directory has not yet been created.
The helper does not read the protected environment file itself. After services
stop, systemd supplies it to a service-account process for the read-only
workspace check. If state was moved, reconcile
the recorded path as described in [Move an existing state directory](#move-an-existing-state-directory)
before uninstalling. For older installations, supply the verified active
state path when configuration is present. The service-account check compares
the configured path with the confirmed path without displaying the environment.
A mismatch blocks removal, including on resume. Resolve the configuration and
state record before retrying.
If installation stopped before the release switch or workspace initialization,
use the state path recorded by the install journal. The helper uses the verified
staged release for a read-only database check. It accepts an empty database or,
once initialization started, the default workspace alone. A missing state
directory is acceptable at these stages. An empty root-owned directory left
before ownership was set is preserved for inspection. Other workspaces or an
unrecognized database schema block removal.
An empty root-owned state directory that predates configuration is also preserved
when it is not group or other writable. An interrupted release switch can leave
`.orcheo-next` behind. The helper removes it only when the protected install or
upgrade journal identifies its verified target. A custom or changed link requires
manual inspection before removal.

Managed server releases are preserved by default. For releases carrying this
installation's ownership marker, repeat `--delete-server-release /absolute/path`
for each release to include in both preview and confirmation. Selecting a release
attests that no other database or profile registry uses it; verify that first.
The helper checks the owned registry for other references and checks workspace
IDs after stopping services. It removes the registry only when its entries all
refer to the selected releases. Shared references block removal. Older unmarked
releases, migrated registries and releases used by other installations require
manual inspection and removal after checking all consumers. Never infer ownership
from a release name or root ownership alone.
Use `--delete-backups` to remove managed backup dumps and
`--remove-account` to remove an installer-created service account. These
options must be supplied to both preview and confirmation. Confirmation checks
the current inventory against the supplied preview digest. If anything changes,
run a new preview and review its digest before confirming. The account home
is retained for separate inspection. Existing or shared accounts are never
removed automatically. The installer records the account UID and unique comment
and checks both at preview and deletion. Older records without this identity
cannot authorize account removal. Other workspace state, database workspaces
or custom units require manual coordination. If the database check fails after
stopping services, they remain stopped. Resolve the cause and review the
installation before resuming.

The command stops and disables the API, worker and Beat before removing files.
If interrupted, preview again and repeat with `--confirm "$DIGEST"` using the
returned digest to continue the
recorded removal. The helper stops and disables services again on resume and
checks that they are stopped. The database workspace check repeats after each
stop. Configuration and executable releases remain available until state removal
finishes. Finalization checks again while configuration is available, then
removes it before executable releases. If interrupted after configuration is
removed, only non-state resources remain and the helper verifies units are
stopped. Before stopping, it rechecks the effective systemd
units and rejects changed drop-ins, instance overrides or pending reloads. If a
template is missing but its instance is running, inspect and resolve it manually
before resuming. Directory removal first renames each verified tree to a
journaled temporary sibling. An interrupted deletion resumes from that sibling.
Do not move or modify it during recovery. It preserves the legacy checkout when removing
its supported helper link. Migrated profile registries and older registries
without explicit exclusive ownership are preserved. If the installed helper has already been removed, use the
trusted bootstrap:

```sh
sudo /usr/bin/python3 -I /opt/orcheo-bootstrap/deploy/orcheo-deploy.py uninstall --state-dir /var/lib/orcheo-state/workspace
sudo /usr/bin/python3 -I /opt/orcheo-bootstrap/deploy/orcheo-deploy.py uninstall --state-dir /var/lib/orcheo-state/workspace --confirm "$DIGEST"
```

On resume, the helper checks the remaining entries in the renamed state
directory before continuing deletion. If an unexpected entry is found, inspect
it and the journal before resolving the conflict.
For older installations without a recorded state path, specify the active path
with `--state-dir`. Both recorded and older paths must contain only the default
workspace's regular `default.json`, `default.lock`, `default.worker.lock` and
`default.worker-active` files or its `default.exports` directory. Other entries
and symlinks block automatic removal.

The journal is `/var/lib/orcheo-deploy-uninstall.json`. Version 6 is required
for automatic resume; older journals require manual inspection. The helper
records each removal only after syncing the resource's parent directory.
An absent path without a completion record blocks removal unless its verified
rename sibling is present. If the sibling is missing during deletion, or a file
was unlinked before its completion record was saved, the helper cannot establish
what happened. It stops before removing further resources.

Keep the journal and backups. With services stopped, inspect the recorded path,
the journaled sibling and any external moves. If the original resource or sibling
can be returned with its identity intact, restore it to its recorded location
and retry. Otherwise, have the operator reconcile the inventory and actual
resources manually, including state and keys, before completing removal.
Do not edit or delete the journal to bypass the check. If a resource changed
or is mounted, removal stops. Inspect the journal and resource ownership and
mounts before resolving the conflict; do not delete the journal to bypass it.
Additional systemd instances or newly installed managed units also block removal.
Inspect their ownership and running state before coordinating their removal.
Removal cannot restore deleted state or keys. Recover from the secure backups
on a separately prepared host and reconcile any uncertain external writes
before resuming execution.

After installation, use these commands from any directory.

```sh
sudo orcheo-deploy status
sudo orcheo-deploy doctor
sudo orcheo-deploy upgrade
command -v orcheo
orcheo --help
```

The installer and upgraded helper create `/usr/local/bin/orcheo` as a symlink
to `/opt/orcheo/.venv/bin/orcheo`. It follows the active release on upgrades.
Ubuntu normally includes `/usr/local/bin` in the user's PATH. If your shell
does not, add that directory to your shell's PATH or use the absolute command
path. Commands needing workspace configuration still require the appropriate
service environment and permissions.

If `/usr/local/bin/orcheo` already belongs to a different installation, the
helper stops with `custom-cli-entry` before deployment. Review and move the
existing entry if it is safe to do so, then retry. The helper never overwrites it.
Existing installations receive the link when the updated trusted helper runs.

The upgrade fetches `origin/main` from the saved checkout as the deployment
user. It stages the release and Chromium, verifies a PostgreSQL backup under
`/var/backups/orcheo`, pauses execution, migrates, checks compatibility and
starts the services. The previous release is retained. The helper seals each
build into root owned files. It checks systemd units against its reviewed
policy and rejects instance units, drop-ins and pending systemd reloads.
If the build changes during sealing, the helper rejects conflicting paths
and leaves the incomplete release for inspection. Status uses the system
systemctl with a restricted environment.
It runs database backup code as the service account and installs
Chromium system packages with apt. The Git user must have access to the
repository. If SSH authentication relies on an agent,
preserve only `SSH_AUTH_SOCK` through sudo if your sudo policy permits it.

The helper checks effective systemd units before installing packages or
staging a release. A conflicting drop-in blocks installation and reports its
path. Inspect `systemctl show orcheo-api@default -p FragmentPath -p DropInPaths -p NeedDaemonReload`
(substitute the reported unit). Review the override with the host administrator:
global or unit overrides can weaken the supplied sandbox and resource limits.
Only after reviewing dependencies, remove or adjust the unapproved override,
run `sudo systemctl daemon-reload`, and retry. Do not disable the helper's
hardening checks. Package, PostgreSQL, uv, dependency and Chromium progress
appears on stderr, with a message every 30 seconds during long commands;
the final JSON result remains on stdout.

To adopt an existing installation, provision the trusted bootstrap and clone
the deployment checkout as above, then run:

```sh
cd ~/orcheo-src
sudo /usr/bin/python3 -I /opt/orcheo-bootstrap/deploy/orcheo-deploy.py \
  upgrade --source "$HOME/orcheo-src" --deploy-user "$(id -un)"
```

The helper supports the standard units and one `default` workspace. It preserves
the existing environment file and keys. A previous `/opt/orcheo` directory is
renamed under `/opt/orcheo-before-<timestamp>` when switching releases. It
stops if it finds custom unit files or additional workspace environment files.
The installed `orcheo-deploy` entry runs a root owned snapshot under
`/usr/local/lib/orcheo-deploy` with isolated system Python. Upgrades never
replace that helper from the fetched release. Privileged commands from the
application environment are refused. To update the helper or its unit policy,
have an administrator review and provision a new trusted bootstrap, then run
its upgrade command above. The bootstrap retains the previous snapshot and
refreshes the installed helper after a successful upgrade. Helpers installed
from older versions of `main` can fail to start because their Python snapshot
omits required modules. Use the reviewed bootstrap directly in that case.
Existing helper snapshots can upgrade to releases that accept their legacy state
checks. State may share a disk with the application or local PostgreSQL; the
helper still checks service access and workspace history before pausing.
If an upgrade fails after pausing, inspect `status` and `doctor`. The helper
records the sealed release and verified backup in a protected upgrade journal.
Correct the reported problem, then run `sudo orcheo-deploy upgrade --resume`
if the installed helper supports resume. If its snapshot predates resume, use
the reviewed, root-owned bootstrap provisioned above instead.

```sh
sudo /usr/bin/python3 -I /opt/orcheo-bootstrap/deploy/orcheo-deploy.py upgrade --resume
```

The installed helper is updated only after a successful upgrade. Never run
the deployment user's writable checkout as root.
This continues the recorded release without fetching or backing up again. A
normal upgrade refuses to proceed while the journal exists. The resume command
rechecks the release and keeps execution paused until compatibility and doctor
checks pass. See [workspace-managed local connection secrets](#workspace-managed-local-connection-secrets)
if doctor reports `WORKSPACE_SECRET_MIGRATION_REQUIRED`. Do not restore a database
backup merely to undo a migration. An incomplete or unprotected staging directory
is retained for inspection. Inspect and remove abandoned
directories after confirming no service uses them.

### Resume a failed installation

The installer records account ownership intent and creates or verifies the
service account before checking database connectivity and the absence of an
existing Orcheo schema. The check runs as that account before writing the
configuration or creating the state directory. Correct a failed preflight and
repeat the install command. The root-owned journal at
`/etc/orcheo/install-in-progress.json` records the release and state path.
The service account may already exist after a failed check. If configuration
has not been written, the installer prompts for database credentials again.
Once configuration exists, repeat the same command to resume with the original
keys and data. A prepared retry repeats the database check using the protected
service environment.
If the helper has not yet been installed, use the bootstrap command above.

If initialization lost its reply, the helper reads the database head, state
head and operator grant. It continues when they agree, retries when both
stores are empty, and stops when the outcome is uncertain. In that case keep
the configuration, journal and state intact. Inspect the database and state
using the [restore checklist](#restore-checklist) and a verified
backup before taking corrective action. Do not delete the journal or initialize
the workspace again to bypass the check. If systemd reports a pending reload,
inspect the installed units and drop-ins before reloading and retrying.

### Move an existing state directory

No move is needed to upgrade. If you choose to move state, pause execution
and stop Beat, the worker and API. Copy the complete directory to an empty
destination preserving ownership, permissions and files. Retain the original
for recovery. Securely update ORCHEO_STATE_DIR in the protected configuration
without changing the database URL, token or keys. Verify history against the
database before starting the API and resuming execution. If verification fails,
keep execution paused and follow the [restore checklist](#restore-checklist).

After verifying the new active directory, securely update only the `state`
field in the root-owned `/etc/orcheo/deploy.json` to the new absolute path
before using uninstall. Preserve all other fields and the file permissions.
Keep the original recovery copy outside the active path. Uninstall requires
the explicit active path to match this record; inspect both before confirming.

For installations predating Beat or using custom units, follow the
[runtime update procedure](#runtime-and-server-updates) and the cutover steps
below before adopting the helper.

## Celery workflow cutover

Provision a private Redis broker before upgrading. Set `ORCHEO_BROKER_URL`
in the workspace environment to its `redis://` or `rediss://` address. The
default is `redis://127.0.0.1:6379/0`. Use TLS and broker authentication
where the connection leaves the host, and restrict access to the service
accounts. Keep broker credentials out of logs and shared command history.
Use a dedicated broker with persistence, adequate memory and
`maxmemory-policy noeviction`. Monitor rejected writes and avoid sharing
eviction pressure with a cache. PostgreSQL listeners need a session
connection.

Pause execution and stop the old API, worker and any running Beat for each workspace before
installing the new build. Confirm the old worker's entire execution group
has terminated. Install the new systemd units, migrate the workspace with its
environment loaded, and run `orcheo doctor --json`. Restart the API, start
`orcheo-beat@<workspace>` and `orcheo-worker@<workspace>`, then resume
execution. Beat publishes queued work and fires schedules. The API no longer
runs the scheduler. The old and new schedulers share an advisory lock, but
the stopped-service cutover also prevents mixed-version execution. Queued
runs from before the upgrade are backfilled automatically. A broker outage
leaves queued work in PostgreSQL for publication when the broker returns.

Install and enable [orcheo-beat@.service](orcheo-beat@.service) alongside
the API and worker. If Beat is stopped, schedules and queued work wait.
Inspect the worker's run state before resubmitting anything. An interrupted
write can be `unknown` and requires manual reconciliation.

Beat wakes on committed schedule and queue changes and on due deadlines.
It rescans within 30 seconds if a notification is missed. Beat queues an
idempotent retention pass at startup and hourly. Workers process it under
the same history fence as other maintenance. If Redis is unavailable, restore
the broker and restart Beat if an immediate retention pass is needed.
`orcheo doctor --json` checks the broker with a read-only ping without
printing its credentials. An invalid `ORCHEO_BROKER_URL` fails the broker
check with `SERVICE_CONFIGURATION_REQUIRED`; correct the URL and rerun the
doctor. Other host checks still run.

`orcheo worker --once` is a bounded recovery probe used by the execution-slot
drill. It acquires the same slot and can execute one queued run directly.
Use the supervised worker and Beat units for routine execution.

## Upgrade to schema 8

Stop the API, worker and any running Beat for each workspace before installing this build.
With that workspace's environment loaded, run `orcheo migrate --json` as
the service account. Migration 7 backfills invocation paths in run history
under the workspace history fence. Migration 8 adds publication intents and
schedule notifications. Run it once for every workspace sharing
the database, then run `orcheo doctor --json` and restart the services.
An unverified history must be recovered before the backfill can proceed.

The worker permits eight concurrent tool calls by default. Set
`ORCHEO_TOOL_CONCURRENCY` to an integer from 1 to 100 in the workspace
environment to change the limit. Collection concurrency is set in each
workflow. Review the graph-qualified write paths and their invocation limits
when authorizing a batch run.

## Installation

Follow these steps once per workspace. Run each local `orcheo` command as the
service account with the workspace's environment file loaded, for example:

```sh
sudo -u orcheo sh -c 'set -a; . /etc/orcheo/default.env; set +a; exec /opt/orcheo/.venv/bin/orcheo doctor --json'
```

1. **Prepare the host.** Use a dedicated Linux host running systemd with
   cgroup v2, PostgreSQL 17 or later, Python 3.12, uv, bubblewrap and
   unprivileged user namespaces. Create a service account named `orcheo`.
2. **Install Orcheo.** Place a clean copy of this project in `/opt/orcheo`,
   install the pinned dependencies with `uv sync --locked --no-dev` and give
   the service account read access to the installation and MCP artifacts.
   Then fetch the [browser server](#the-browser-server)'s Chromium, as the
   user that ran `uv sync`, after its system libraries (Ubuntu or Debian).
   The first library is needed to run Playwright itself:

   ```sh
   sudo apt-get install -y libatomic1
   sudo /opt/orcheo/.venv/bin/python -I -m playwright install-deps chromium
   /opt/orcheo/.venv/bin/orcheo browser install
   ```
3. **Create the database.** Create a standalone database and login for
   Orcheo with UTF8 encoding, for example
   `createdb -E UTF8 -T template0 -O orcheo orcheo`. Orcheo refuses any other
   encoding, such as SQL_ASCII, with `DATABASE_ENCODING_UNSUPPORTED`.
   PostgreSQL must have durable commits enabled, with `fsync` and
   `full_page_writes` on. For a database you don't run on this host, read
   [Hosted databases](#hosted-databases) before going on.
4. **Create the state directory.** Use a persistent absolute directory,
   such as `/var/lib/orcheo-state/workspace`, with exclusive service account
   write access. Protect its history and lock files across restarts. Follow
   the audited [restore checklist](#restore-checklist) if state is lost.
5. **Create the export directories.** Create separate writable directories
   for production exports and disposable contract-test exports.
6. **Write the environment file.** Copy
   [workspace.env.example](workspace.env.example) to
   `/etc/orcheo/default.env`, owned by `root` with group `orcheo` and mode
   `0640`:

   ```sh
   sudo install -D -m 0640 -o root -g orcheo \
     /opt/orcheo/deploy/workspace.env.example /etc/orcheo/default.env
   ```

   systemd reads it as root. The commands in this guide load it as `orcheo`,
   which therefore needs to read it and to enter `/etc/orcheo`; no other
   account needs either. Fill it in, quoting a value that has spaces or
   shell characters, since `sh` reads it too; single quotes take a value
   exactly as written. Create the payload key once with
   `/opt/orcheo/.venv/bin/python -I -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'`
   and back it up independently: a restored workspace needs the same key.
   Generate a high-entropy operator token, for example with
   `/opt/orcheo/.venv/bin/python -I -c 'import secrets; print(secrets.token_urlsafe(32))'`.
   New grant tokens must be 32 to 1024 characters without whitespace.
   Credentials belong in the service's environment or credential store.
7. **Place the profile template.** Copy
   [profiles.example.toml](profiles.example.toml) to the path in
   `ORCHEO_PROFILES`. Its reviewed values are completed during
   [server curation](#curate-server-builds). A host that uses only
   [remote servers](#remote-mcp-servers) needs no profile file: remove the
   `ORCHEO_PROFILES` line from its environment file, and `orcheo doctor`
   skips the profile checks, and the sandbox check too unless the browser is
   installed.
8. **Initialize the workspace,** once:

   ```sh
   orcheo init --actor operator --json
   ```

9. **Check the host** with `orcheo doctor --json`, as shown above. Every check
   should pass except the server profile checks, which fail until server
   curation is done.
10. **Start the API.** Install [orcheo-api@.service](orcheo-api@.service)
    [orcheo-worker@.service](orcheo-worker@.service) and
    [orcheo-beat@.service](orcheo-beat@.service) in the systemd unit
    directory, then:

    ```sh
    systemctl daemon-reload
    systemctl enable --now orcheo-api@default
    ```

11. **Start the worker;** runs stay queued until it runs. A host with local
    servers first [curates their builds](#curate-server-builds), which ends by
    checking the host again and starting the worker. A host that uses only
    [remote servers](#remote-mcp-servers) has no builds to curate, so start it
    now:

    ```sh
    systemctl enable --now orcheo-worker@default
    systemctl enable --now orcheo-beat@default
    ```

`orcheo doctor` checks the platform, systemd, cgroup v2, a trial bubblewrap
sandbox as the service account when a local server profile is configured or
the browser is installed, whether the browser starts in that sandbox, the
configuration, PostgreSQL's version, encoding and durability settings, the
schema and workspace, history against the state directory and its
permissions, whether the payload key matches stored data, the server profiles
and connections, the API port and which workflow heads can run. It changes
nothing, so it is safe beside running services. A failed check names its
diagnostic code with a hint, and any failure exits with code `1`. Run it again
after every upgrade or restore.

The API listens on the loopback port in `ORCHEO_PORT`, 5230 by default, and
the CLI and `orcheo mcp` call it there unless `ORCHEO_URL` is set. To rotate a
provider token later, change it at its credential handle, then pause execution,
confirm the worker has stopped and restart the API, worker and Beat.

For legacy single-workspace deployments, to serve several workspaces from one host, give each a name, such as `acme`,
for its `orcheo-api@acme`, `orcheo-worker@acme` and `orcheo-beat@acme` units and its
`/etc/orcheo/acme.env`. In that file set:

- `ORCHEO_WORKSPACE=acme`, the same name. The units set it from their instance
  name, but `orcheo init`, `orcheo doctor` and other commands run by hand only
  read the file, and would act on `default` without it.
- its own `ORCHEO_PORT`;
- `ORCHEO_PUBLIC_URL` to match: `http://localhost:<port>` for loopback access,
  or the workspace's own hostname behind the proxy.

Where this guide names `default.env` or a `@default` unit, use that workspace's.

### Hosted databases

Orcheo needs a session-level connection: the worker and the scheduler hold
advisory locks and listen for notifications, which a transaction-mode
connection pooler can't keep. Give `ORCHEO_DSN` the provider's direct or
session-mode address with TLS, such as
`postgresql://orcheo@db.example.com:5432/orcheo?sslmode=verify-full&sslrootcert=/etc/orcheo/database-ca.crt`,
where `sslrootcert` names the provider's CA certificate (for a publicly trusted
one, the host's `/etc/ssl/certs/ca-certificates.crt`), and put the password in
`PGPASSWORD` in the environment file rather than in the address.

> **Warning: a hosted database may expose Orcheo's tables.** Some providers
> serve the `public` schema, where Orcheo creates its tables, through a web
> API, and give that API's roles full access to every new table there. Anyone
> with the project's public API key could then read Orcheo's tables or add an
> operator grant. Orcheo revokes privileges on its tables from PUBLIC and the
> roles `anon`, `authenticated` and `service_role` when present during
> `init` and `migrate`. Doctor checks those roles for effective access.

Use a database with no such API, or turn the API off where possible. Run
migrations as the table owner. If your provider uses other web API role names,
before `orcheo init`, connected as the login in `ORCHEO_DSN`, stop new tables
from being granted to the API's roles, named here `api_role`:

```sql
ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM api_role;
ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON SEQUENCES FROM api_role;
```

For those additional roles, after `orcheo init` and every `orcheo migrate`, check as the same login
that this lists nothing:

```sql
SELECT table_name, grantee, privilege_type FROM information_schema.table_privileges
WHERE table_schema = 'public' AND grantee IN ('api_role', 'PUBLIC');
```

If it lists anything, revoke it with `REVOKE ALL ON ALL TABLES IN SCHEMA public
FROM api_role` and the same for `SEQUENCES`, then check again.

### Worker supervision

The production worker requires a systemd cgroup. The dedicated external
execution slot and PostgreSQL advisory lock guard worker ownership. The
unit's mixed kill mode terminates the worker first, gives remaining processes
a bounded grace period, and then kills the surviving cgroup processes.
The replacement checks the durable previous execution-group identity. If
cleanup cannot be confirmed it refuses execution. Inspect the cgroup with
`systemctl status` and confirm all tool processes are gone before recovery.
A move to another host requires disabling the old supervisor and independently
confirming its entire execution group has terminated.

### Public access through a reverse proxy

The API binds only to loopback. To use the console, the CLI and agents from
anywhere, put a TLS reverse proxy on the same host in front of it, at the
root of its own hostname. The proxy adds no login of its own: Orcheo's
sign-in is the only access control, and agents connecting with OAuth
couldn't pass a second one. Every route except sign-in, OAuth, discovery
metadata, webhook deliveries and the console's static files requires a
valid token. The remote sign-in callback and the client metadata document,
described under [Remote MCP servers](#remote-mcp-servers), are public too.

With [Caddy](https://caddyserver.com/), which obtains the certificate and
sets `X-Forwarded-For` itself:

```caddy
orcheo.example.com {
	header Strict-Transport-Security "max-age=31536000; includeSubDomains"
	request_body {
		max_size 5MB
	}
	reverse_proxy 127.0.0.1:5230 {
		# Send event streams to the client as they are written.
		flush_interval -1
		transport http {
			read_timeout 70m
		}
	}
}
```

With nginx, in the `http` block:

```nginx
limit_conn_zone $binary_remote_addr zone=orcheo_clients:10m;

server {
    listen 443 ssl;
    http2 on;
    server_name orcheo.example.com;
    ssl_certificate     /etc/letsencrypt/live/orcheo.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/orcheo.example.com/privkey.pem;
    add_header Strict-Transport-Security "max-age=31536000; includeSubDomains" always;

    client_max_body_size 5m;
    client_header_timeout 30s;
    client_body_timeout 30s;
    limit_conn orcheo_clients 20;

    location / {
        proxy_pass http://127.0.0.1:5230;
        proxy_http_version 1.1;
        proxy_set_header Connection "";
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
        # Event streams and MCP subscriptions must not be buffered, and stay
        # open for up to an hour.
        proxy_buffering off;
        proxy_read_timeout 70m;
    }
}
```

> **Warning: don't let a CDN cache Orcheo.** A CDN or tunnel service in front
> of the API may tell browsers to keep the console's scripts for hours, although
> Orcheo sends them with `Cache-Control: no-cache`. After an upgrade a browser
> then runs old scripts, or old and new together. Set a rule there that bypasses
> its cache for Orcheo's hostname. A browser that loaded the scripts before the
> rule keeps them until they expire, unless its cache is cleared.

Keep the bypass rule for the Orcheo hostname across upgrades. Console
responses use `no-cache` and an ETag for revalidation. A CDN rule can
override those headers, so verify the headers at the public address after
changing the CDN configuration.

Then set, in the workspace's environment file, and restart the API:

```sh
ORCHEO_PUBLIC_URL=https://orcheo.example.com
ORCHEO_TRUST_PROXY=1
```

`ORCHEO_TRUST_PROXY=1` makes rate limits count the address the proxy saw;
the API accepts it only from a connection on loopback, so set it only when
clients can't reach the API except through the proxy. Plain HTTP public
addresses are refused except on loopback, such as an SSH tunnel, which
remains an alternative to a proxy for CLI access.

The API cuts off slow, oversized and excess requests itself, so one client
can't starve signed-in ones. Each limit has a setting in the environment
file; the API refuses to start if one isn't a positive whole number, and
`orcheo doctor` reports the values in force under `public access`.

| Setting | Limit | Default |
| --- | --- | --- |
| `ORCHEO_MAX_BODY_BYTES` | Request body; twice this at `/mcp`. Larger bodies get `413` and the connection closes. | 2097152 |
| `ORCHEO_READ_TIMEOUT` | Seconds to send headers, and then the body. Slower headers close the connection; a slower body gets `408`. Also how long a client may take none of a reply before the connection closes. | 30 |
| `ORCHEO_KEEPALIVE_TIMEOUT` | Seconds an idle connection stays open. Also how long the rest of a body may take to arrive after a reply that didn't wait for it. | 5 |
| `ORCHEO_MAX_CONNECTIONS` | Open connections; others get `503` and `Retry-After` | 200 |
| `ORCHEO_MAX_STREAMS_PER_ACTOR`, `ORCHEO_MAX_STREAMS` | Open event streams per actor and in total; others get `429` | 5, 100 |
| `ORCHEO_STREAM_LIFETIME` | Seconds an event stream stays open before the client reconnects with its cursor | 3600 |
| `ORCHEO_API_THREADS` | Operations served at once | 32 |

A request that waits for events or for a run to finish holds one of those
threads until it returns. At most half of `ORCHEO_API_THREADS` wait at once,
and for each actor as many as `ORCHEO_MAX_STREAMS_PER_ACTOR`, up to 7; others
get `429` with `STREAM_LIMIT`.

A workflow's input pattern, like a [remote tool's schema](#remote-mcp-servers),
can take hours or gigabytes to check a value against. Such checks run in child
processes, at most two at once, each killed after five seconds and limited to
256 MiB of address space, which leaves room for both within the API unit's
`MemoryMax`. A request that finds no place gets `503` with `SERVICE_BUSY`. A
webhook sender retries, and a due schedule fires on a later tick.

Failed token checks and webhook deliveries that fail verification are
limited to 60 per client address in five minutes, after which the API
answers `429`. A request that a recognized token isn't permitted to make
doesn't count. Agents' authorization requests are limited to 60 per client
address in 15 minutes. Run one API process per workspace: authentication rate
limits and event fan-out are kept in its memory. Webhook run limits use shared
history; instances serving one workspace must share its state volume and locks.

### Remote access and grants

A client sets `ORCHEO_URL` to the public address, or to the API on
loopback, and `ORCHEO_TOKEN`. To create separate read/publish and execute identities, keep
their generated credentials in appropriately restricted environment variables
and apply grants through the operator credential.

```sh
orcheo grants apply editor --permission read --permission publish --token-env EDITOR_TOKEN
orcheo grants apply runner --permission read --permission execute --token-env RUNNER_TOKEN
```

New grant tokens must be 32 to 1024 characters without whitespace. Generate
them randomly with `python3 -I -c 'import secrets; print(secrets.token_urlsafe(32))'`.
Existing tokens remain valid until replaced or removed. Grants and their
tokens do not expire automatically. Rotate tokens regularly and remove unused
ones. Email and OAuth sessions expire separately.

Revocation uses the same command with the permissions that remain, or
`--no-permissions`. Whatever a command leaves out keeps its value, so
`orcheo grants apply editor --token-env EDITOR_TOKEN` replaces only the token.
A variable that is unset or empty is an error (`CREDENTIAL_REQUIRED`), and the
last administrator with a token keeps `administer` (`LAST_ADMINISTRATOR`).
In **Workspace**, administrators can add users with email addresses and
service accounts for scripts and integrations. Under **API keys**, create a
named key for either kind of actor and select permissions from its grant.
An actor can own multiple keys. Copy the token when it is shown and store it
securely. Keys do not expire automatically.

Rotate or revoke a key from its row. The old token and agent sessions approved
with it stop working immediately. Email sign-ins stay active. Rotating a key
used by the console updates that console's sign-in. Revoking the last key with
effective administrator access is refused (`LAST_ADMINISTRATOR`).

The host command `orcheo grants apply --token-env` replaces the actor's default
key and ends all its sessions. Existing tokens migrate to default keys with
their owner's permissions. Actors without email addresses migrate as service
accounts. Review actors with `orcheo grants list --json` or in Workspace.
Administrative actions, including grant and connection
changes, package registration, pauses, compatibility checks and loss
acknowledgments, are recorded with their actor and time. Read them with
`orcheo audit list --json`, newest first, filtered by `--action` and paged
with `--before` set to the previous page's `next`.
Connection restrictions, cancellation, revocation and execution pause share the
dispatch lock.

## Curate server builds

### Add a local server with the CLI

On the service host, load the workspace environment and use a token with
`read` and `administer` permissions in `ORCHEO_TOKEN`. The operator needs write access to the existing
`ORCHEO_PROFILES` file and its directory. To register an installed executable, run

```sh
orcheo servers add myserver -- /opt/myserver/bin/server
```

If the registry permission check fails, run as a host administrator with write
access to the registry directory and its `.lock` file.

For a managed installation, the CLI is at `/usr/local/bin/orcheo`, linked to
`/opt/orcheo/.venv/bin/orcheo`. A root shell can load the protected
environment and run registration with the configured profile file

```bash
sudo -i
set -a
. /etc/orcheo/default.env
set +a
/opt/orcheo/.venv/bin/orcheo servers add myserver -- /opt/myserver/bin/server
```

Exit the root shell after registration. New installations create the empty
profile registry automatically. For an older installation without a registry,
create a root-owned file readable by `orcheo`, set `ORCHEO_PROFILES` in the
service environment and restart the API, worker and Beat after pausing and
draining the workspace. Preserve any existing profiles.

### Migrate a profile registry to TOML

An explicit `ORCHEO_PROFILES` path remains authoritative, including for JSON.
To migrate, pause execution and drain active runs. As a host administrator,
create a new private copy at a destination that does not exist:

```sh
sudo orcheo profiles migrate /etc/orcheo/profiles.json /etc/orcheo/profiles.toml
sudo chown root:orcheo /etc/orcheo/profiles.toml
sudo chmod 0640 /etc/orcheo/profiles.toml
```

The command leaves the source intact and refuses to replace an existing file.
TOML sources are copied verbatim, including empty and comment-only registries.
Each named profile must be a table. Invalid entries are rejected before a copy
is created.
Registration requires separate
`[profiles.NAME]` tables; convert inline `profiles = {...}` layouts to separate
tables before adding profiles. Unsupported layouts are rejected before any
server installation or discovery.
If the destination exists, review both registries and choose a new destination
instead. Conversion fails without publishing a copy if a value cannot be
represented in TOML. Review the copy and set `ORCHEO_PROFILES` to its path in
the service configuration. Restart the API, worker and Beat, run the runtime
and doctor checks, then resume execution. Keep the original until the checks
pass. For a custom path, use the same path in the service configuration and
ensure the service account can read it. Registration also requires host write
access to the file and its parent directory.

For a production source checkout, pass the directory after `--` instead.
Run as root with the workspace environment loaded. The command copies the
checkout to a new release under `/opt/orcheo-servers/.releases/NAME`, installs the server there and registers
the copy. Its `orcheo-server.toml` must declare a server command and may
declare an installation command. The copy excludes Git metadata, virtual
environments, `node_modules`, caches and `.env` files. Source symlinks are rejected. Installed
files are owned by root and readable by the `orcheo` group.

If the executable is missing, Orcheo asks before running the installation on
the host. `--install` also runs the declared command when the launcher exists.
For approved unattended installs, use
`--trust-definition --install`. Installation can download dependencies and
run package build code as the dedicated `orcheo-build` account for production
source registrations. The completed release is copied into root-owned files.
The build receives a restricted environment without Orcheo tokens. Production
discovery runs as the `orcheo` service account inside the sandbox. Existing
executables are reused unless `--install` is supplied.
For `uv` installations, the CLI also looks at `/opt/orcheo-tools/uv/bin/uv`
when `uv` is absent from `PATH`.

```sh
orcheo servers add myserver --network -- /home/ubuntu/myserver
```

An existing managed release is never overwritten. Local package manifests are
immutable: removing a profile does not free its package name for a different
contract. Register a release with changed tool schemas under a new name and
update the workflows that use it. A preview or failure before profile creation
removes the unused copy. Once profile creation begins, the directory is retained
for recovery. Retired releases can be removed after confirming no profile uses them.

A source definition can include

```toml
[server]
command = [".venv/bin/myserver"]

[install]
command = ["uv", "sync", "--locked", "--python", "3.12"]
```

These tables go alongside the version and other settings shown below. The
installation runs in the managed copy, or in the original checkout with
the current user's permissions for development. Use a trusted checkout and review
the command before approving it. The `--network` flag controls server
execution access, and installation may independently need network access.

The command looks for `orcheo-server.toml` beside the executable. For an
executable in `.venv/bin`, it also checks the project root. If no definition
exists, registration uses the command and discovered tools directly. The
development CLI finds the launcher's private profile file and reads the
checkout's `.env` for API settings when `ORCHEO_PROFILES` is unset.
For a local development checkout, `servers add` automatically uses development
discovery when the registry and `.env` are present and the API is on loopback.
This runs the server on the host without Linux confinement. Production uses
the configured service profile file and confined discovery. If `ORCHEO_URL` or
`ORCHEO_DSN` is already set, the CLI does not select a checkout registry;
set `ORCHEO_PROFILES` to the service's registry if it is not the system default.
For `servers discover --development`, the current directory's registry takes
priority over the module checkout's registry and the system registry. An
explicit `ORCHEO_PROFILES` path takes priority over all discovery. If doctor
reports an access failure, check read permissions on the registry and its parent
directories as the service account.

### Remove a local server

Run the host command with the service environment and an administrator
token. For a development checkout, use

```sh
orcheo servers remove gathereasy --dry-run
orcheo servers remove gathereasy
```

The command detects the checkout's `.orcheo-dev/profiles.toml` and loads its
`.env` when no host configuration is set in the environment.

In production, pass `--env-file /path/to/service.env` or export the service's
`ORCHEO_DSN`, `ORCHEO_STATE_DIR`, `ORCHEO_PAYLOAD_KEY` and
`ORCHEO_PROFILES` alongside `ORCHEO_TOKEN`. Use `--workspace ID` to select
a workspace. Review affected revisions and triggers at the prompt. For
unattended removal, supply `--yes` and the preview's `--accept-impact` digest
when revisions are affected.

The command removes the workspace connection and its host profile.
The command prepares the replacement registry and preserves its ownership before
removing the connection. If preparation fails, run as a host administrator with write access
to the registry directory and its `.lock` file, then retry. If other
connections use the profile, remove them first with `--keep-profile`, then
remove the final connection without it. Restart the API, worker and scheduler
after deleting the profile to clear cached profiles. The source checkout,
virtual environment, package history and run history remain. Workspace users
cannot remove local servers from the console or API. Built-in servers cannot
be removed.

To keep the existing connection and workflow namespace when updating a source
server with unchanged tool schemas, load the service environment as above and
pause and drain every workspace using the profile first. Stage the new
release with `servers add NAME --replace --trust-definition --install -- /path/to/checkout`.
The command saves the previous registry and returns the candidate build digest.
Restart the API, worker and Beat to load the new profile while workspaces remain
paused. In each affected workspace, run `orcheo servers approve NAME --build DIGEST`
and verify the result before resuming execution. If approval fails, restore the
previous registry, restart the services and verify the previous build. Supply
`--use-definition-verification` when the replacement needs a new offline test
command. Replacement retains the existing reviewed contract cases, network access,
credential settings, timeout, and artifacts and mounts outside the previous
release. It leaves out that release's own files, which are the managed copy,
the directory holding its `orcheo-server.toml` and the paths in its commands,
so the server keeps working when an older checkout or installation changes or
is removed. Repeat any server arguments after the new checkout directory, and
pass `--artifact` or `--read-only-path` for anything else there that is still
needed. The command lists what it left out of an older checkout or installation.
Change secret bindings separately on the Connections page. The command checks
all workspaces using the profile before updating it.

A server can provide a definition such as

```toml
version = 1
name = "myserver"

[[secrets]]
env = "API_TOKEN"
description = "Service API token"
required = true

[build]
artifacts = ["../lib"]

[sandbox]
network = true
read_only_paths = []

[verification]
command = ["offline-server"]
review = "review.json"
```

Paths are relative to the definition file. Review the definition and its
artifact and mount paths when prompted. Use `--trust-definition` only after
reviewing them for unattended registration. Network access still requires
`--network`. Secret values are created on the Workspace page and bound to
each declared variable on the Connections page. Required secrets must be
bound before execution.

By default, registration discovers schemas, classifies tools as writes and
checks the advertised contracts without calling tools. This is schema-only
verification. Use `--use-definition-verification` to opt into the definition's
offline command and reviewed cases. Explicit `--test-command-json` and
`--review` remain available. Review the command, tool policies and test cases
before using them.

The command adds the profile, registers the manifest and connection, and runs
the compatibility check. It pauses dispatch if the workspace was running and
resumes it after a successful check. A workspace already paused stays paused.
On a systemd host, it stops the active `orcheo-worker@WORKSPACE.service`
after running jobs finish, then starts it after verification. The operator
needs permission to control the unit. Use `--worker-unit UNIT.service` for
a different unit. Stop any manually managed worker before registration so
the compatibility check can acquire the execution slot.
The **Add local server** button on the Connections page prepares the host
command for copying.

Use `--artifact /absolute/path` for additional dependencies or directories
that must be included in the build. Repeat `--read-only-path /absolute/path`
for additional mounts. Executables and absolute paths in their arguments are
included automatically. Do not put credentials in command arguments.
With `--network` in production, registration also mounts `/etc/resolv.conf`
and `/etc/ssl/certs` read only. Both paths must exist on the host. Add any
custom CA file with `--read-only-path` if the server needs one. These defaults
are saved in new profiles and do not change existing registrations.
Development mode runs without confinement and requires the API and worker
to use their development mode too.

For unattended use, supply a reviewed JSON file with `--review review.json`.
Use `--preview` before the command separator to inspect the discovered schemas
and fingerprints without registering.
This authorizes registration and the pause and resume described above. Keys
are the upstream tool names, without the package prefix. For example

```json
{
  "lookup": {
    "effect": "write",
    "decoder": "text",
    "summary": "Look up a record.",
    "success": {"args": {"id": "sample"}, "expect": "Sample record"},
    "failure": {"args": {"id": "missing"}, "expectError": "MCP_TOOL_ERROR"}
  }
}
```

Only select `read` after reviewing the server's behavior. For JSON results,
the discovered output schema is used when available. Supply a `result`
schema in the review when a more specific schema is needed. The command
stores the generated manifest and connection file in a private directory
beside the profile file. Its JSON result includes that directory. If a
registration stops partway through, the diagnostic identifies the stage,
connection ID and recovery directory. Inspect the saved files and current
workspace state before completing registration with `packages apply`,
`connections apply` and `runtime check`. A failed check can leave dispatch
paused and the worker stopped. Start the worker after a successful check and
resume only when the workspace is ready.

Running services admit newly added profile names from the trusted profile
file. Changes to an existing profile still require restarting the API and
worker. Keep the profile file and its directory writable only by trusted
host administrators.

### Manual server curation

The bundled Filesystem package defines a normalized contract for
[Filesystem MCP Server 2.5.0](https://www.npmjs.com/package/@modelcontextprotocol/server-filesystem/v/2.5.0).
The [Linux curation evidence](../project/evidence/upstream/builds.json) records
the historically verified arm64 artifact digests and schema fingerprints.
Install and verify the actual Linux artifacts before use. Install the
Filesystem dependencies with the committed [npm lock](filesystem-server/package-lock.json),
using Node.js 24.12.0 or the verified compatible 24.13.0 patch. Copy the
package files into the server artifact directory, then run
`npm ci --ignore-scripts --no-audit --no-fund`. Include Node and all
dependencies in the artifact list. Avoid commands that install packages or
start containers through a daemon when the worker runs.

Copy and adapt [profiles.example.toml](profiles.example.toml). The current
adapter negotiates the 2025-11-25 MCP legacy stdio profile and handles direct
tool-list change notifications. It re-lists tools before each call when the
server does not advertise notifications. Repeated pagination is retried once;
inconsistent or changed contracts block dispatch. The client never advertises
roots or interactive request capabilities.

The worker launches local tools as children using bubblewrap with a new PID
namespace, a minimal environment and reviewed read-only filesystem mounts.
The Filesystem process has no network and receives only the dedicated export
volume as a writable host mount. Other reviewed local profiles may explicitly
set `network = true` to share the host network. The bundled browser has its own
network restrictions. The profile's test export directory must be disjoint
from the production export directory.

With execution paused, inspect the candidate:

```sh
orcheo servers discover filesystem --json
```

Record the exact build digest, tool schemas, fingerprints and protocol
capabilities. Configure successful and failing contract tests in the profile.
For Filesystem, check that test writes produce the expected bytes in the
disposable directory. Verify denied paths and client roots behavior from the
selected build inside the sandbox. The writer's errors are treated
conservatively as unknown outcomes after dispatch, including tool-reported
failures. Interrupted in-place overwrites may damage the destination file.

A different normalized schema, decoder or upstream schema fingerprint requires
a new immutable package version. Operators can register a reviewed manifest
with `orcheo packages apply manifest.json --recommend`. A custom manifest
includes an `upstreamFingerprint` for each tool. The first published use of
the bundled version freezes its reviewed upstream fingerprint in the catalog.
Connection IDs remain stable across credential rotation and build patches.
Manifest descriptions also contribute to the pinned digest. Catalog displays
may use newer wording while the published manifest keeps its original text;
existing browser 1.1.0 pins need no refresh for the terminology change.

For manual changes to existing profiles, restart the API and worker after
editing the file. New profile names are loaded when first used. Before the
commands below, restart services that still hold an older profile.

```sh
systemctl restart orcheo-api@default
systemctl restart orcheo-beat@default
```

Use `orcheo connections new-id` separately for each new connection. Fill
[connections.example.toml](connections.example.toml) with those IDs, the
independently reviewed fingerprints, artifact digests and restrictions. Keep
the IDs for subsequent edits. Apply the configuration.

```sh
orcheo connections apply connections.toml --dry-run --json
orcheo connections apply connections.toml --json
orcheo connections list --json
orcheo workspace pause --json
orcheo runtime check --json
orcheo workspace resume --json
```

Changing a local connection's alias in the file releases its previous alias.
Published revisions keep their connection IDs. If a legacy local connection
held `browser`, renaming it restores the bundled server under that alias.

Run `orcheo doctor` once more. Every check should pass. Then start the
worker.

```sh
systemctl enable --now orcheo-worker@default
```

Review any blocked revisions and provide `--accept-impact <impact-digest>`
when an applied connection change blocks existing revisions. To change only
policies in a workflow, choose **New revision** on its console page and take each
connection's current policy. An agent can export reviewed public package metadata
with `orcheo packages snapshot --out catalog.json` and set `ORCHEO_CATALOG`
to that snapshot for local search and compilation.
Snapshots include the workspace's connection aliases and local contract digests.
Refresh the snapshot after renaming a connection or changing its recommended
package version so offline compilation uses the current binding.

### Migrate local GitHub pins

Existing revisions and run records retain their original locks for inspection.
Local GitHub connections and pins can no longer dispatch. Pausing execution
first gives you time to review affected triggers and queued runs. Inspect each
workflow head and its triggers, then follow [Remote MCP servers](#remote-mcp-servers)
to register the GitHub App and add the hosted OAuth connection with package
`github_oauth`. Use a free alias such as `hosted-source` while the old
local `source` alias still exists. Review the app's repository access and
read permissions. The hosted provider's read-only hints determine whether a
tool requires write approval. The PR triage aliases appear only when both
required upstream tools have a true read-only hint and the required schema.

1. Choose **New revision from this one**. Change
   `github.get_latest_release` to `github_oauth.get_latest_release` and remove
   the local `version` argument. Change each GitHub selector's
   `connection="source"` to `connection="hosted-source"`. For PR workflows
   change the three local reads
   to `github_oauth.triage_list_pull_requests`,
   `github_oauth.triage_get_checks` and `github_oauth.triage_get_reviews`.
   Confirm the aliases appear in the hosted catalog.
2. Check the workflow and review the new connection and plan digest. Update
   each affected fixture's `expectTarget.tool`, `connection` and
   `connectionId` to match the reviewed pin, and remove the local GitHub
   `version` from the target. Leave other connections unchanged. Keep the
   missing and blank body cases for release exports. Publish the new revision
   after its fixtures pass.
3. Review or cancel queued runs of the old revision. Check any unknown write
   outcomes with the provider before retrying. Re-point each trigger to the
   new revision and review its inputs and new write approval. Re-pointing
   resumes a paused trigger and makes the caller its owner, so keep workspace
   execution paused until the migration is reviewed. Resume execution when safe.
   Have the host administrator remove the old local connection and profile
   with `orcheo servers remove` after reviewing the impact. Remove the retired
   credential reference from the operator's configuration.
   Old revisions and run records remain readable.

The former local profile used `GITHUB_PERSONAL_ACCESS_TOKEN` and
`ORCHEO_GITHUB_TEST_TOKEN`. These legacy settings are ignored by the hosted
integration. Remove them from the workspace environment once no other service
uses them. The hosted OAuth client uses the separate settings described under
[Remote MCP servers](#remote-mcp-servers).

## Workflow terminology

The console now labels published graphs as workflows. Existing
`#/recipes` bookmarks and API `/recipes` routes continue to work alongside
`#/workflows` and `/workflows`. Existing MCP tool calls such as
`publish_recipe` remain supported. Stored revisions, locks and approvals
keep their `recipe` fields and need no migration.
MCP and service diagnostics name source locations `workflow.py` when no
filename was supplied. CLI diagnostics show the path you supplied. Existing
signed locks retain their original source maps.

## Review and publish the release workflow

People publish and run workflows in the [web console](#web-console), and agents
with the [MCP tools](#ai-agents); the CLI only checks workflows offline. Copy the
[example workflow](../project/examples/release.py) and its
[fixtures](../project/examples/fixtures) to the computer you use the console
from. Retain the example fixture inputs as synthetic data.

Fixtures are optional in both publishing paths. Without fixtures, publication
skips simulated execution and write coverage checks. With fixtures, all must
pass, at least one must succeed, and successful fixtures must cover every
write step. In MCP, omit `fixtures` or send `{}`. Pin approval and applicable
runtime contract checks still apply.

1. Signed in with publish access, open **Workflows** and choose **New workflow**.
   Open `release.py`, choose **Check workflow**, review the plan and the pins it
   resolved, and accept them.
2. Copy the reviewed source and docs connection IDs from your connection review
   into the corresponding `expectTarget.connectionId` fields of the fixtures.
   Each fixture must reflect independently reviewed targets. Keep the four
   missing/null/blank body fixtures to prove the write never starts in those
   cases.
3. Open the fixtures on the page and choose **Publish revision**. Publication
   runs every fixture against the plan without calling a server, then stores
   the source, lock, fixture contents and an immutable revision ID.
4. Open the revision and choose to run it. Enter the approved owner and
   repository, review each call's resolved arguments, authorize the write
   steps and submit. The run page shows each step and the named outputs.

A release without notes ends `failed` before the write is sent, so it changes
nothing. A revision that can't run now, for example before
`orcheo runtime check` after an upgrade, is refused with the blocking
diagnostic. For a deployment script that should start a run, create a
[webhook](#schedules-and-webhooks) that verifies a bearer secret and have the
script post to it.

Compare the exported bytes and reported tag with the known release. Treat the
export as untrusted Markdown. In particular, avoid running embedded script
content in an MDX or other executable documentation build.

To edit the destination, choose **New revision from this one**, update only the
`path` argument and the corresponding successful fixture expectation, check
the workflow and publish. Argument-only changes preserve the existing pins.
Approve the new revision separately. Older revisions retain their original
source, route, targets and destination.

To check a published revision offline, download its source, lock and fixtures
from its console page, keep the lock beside the source, and run `orcheo
validate`, `preview` or `test` on it.

## Delete a workflow

With publish access, open the workflow in **Workflows** and choose **Delete
workflow**, or use the `delete_workflow` MCP tool. The console shows the
number of revisions, runs and associated triggers and asks you to confirm their
permanent deletion with the workflow. Execute access is also required when triggers exist.
Finish or cancel queued and running runs first. Creators must close managed mail
schedules through `cancel_scheduled_email` before deleting their workflow.
The creator can include the closed schedule in the workflow confirmation if
they have read, execute and publish access. Otherwise, the creator can preview
and submit cancellation with `remove: true` in both calls; a publisher can then
delete the workflow. A running send cannot be removed until it finishes. If triggers
change while the confirmation is open, review the new preview and confirm again.
For MCP, call `delete_workflow` with `preview: true`, review the counts with
the user, then pass the returned confirmation to delete. Deletion removes the
workflow, revisions, runs and associated triggers. The audit entry and
unlinked request-key fences remain. The name can be reused for a new workflow.
If records change while the confirmation is open, preview and confirm again.
If the console reports that the workflow is in use without listing a blocker,
wait for active work to finish or ask the workflow owner for help.

## Web console

The API serves an operations console at `/ui/`, at
`https://orcheo.example.com/ui/` behind the [reverse proxy](#public-access-through-a-reverse-proxy).
Without a proxy, forward the port over SSH and open
<http://127.0.0.1:5230/ui/> locally.

```sh
ssh -N -L 5230:127.0.0.1:5230 orcheo-host
```

The console addresses the API with relative URLs, but email sign-in, agent
OAuth and webhook URLs need the API at the root of its origin, so serve it
there. Its pages are served with a content security policy that allows
only the console's own scripts and styles and forbids framing the console.
The Plan tab shows the selected revision's Mermaid diagram. Expand a child
graph or the Mermaid source for details. Step labels show the name and effect;
expand **Step and route details** for full names, tools, iteration bounds and
branch expressions. Wide diagrams scroll horizontally inside the frame.
Large graphs show a grouped list of
connections to keep the console responsive, including each step's collection and
bounds. Long paths are abbreviated while keeping comparison operators and each
step's item bound and concurrency visible. Fork labels also appear on arrows into
joins. Indexed paths and quoted keys use brackets, and branch numbers retain
their stored precision. If numeric
text is unavailable, the diagram marks it
unavailable. The revision details retain the full plan. If rendering fails, the other
revision tabs remain available. The diagram renderer is served locally in a
sandboxed frame, so the console needs no external diagram service.

Sign in with a code emailed to the address on your grant, or with a token
issued through a grant. The console keeps credentials in the browser's
origin-local storage and sends them only to the API. Tabs share the sign-in,
which survives closing and reopening the browser. Signing out clears it across
tabs. Use a trusted browser profile and protect it as you would an access token.
The console shows only the controls the
token's permissions allow, and the API enforces the same permissions.
Administrators also add and change users and read the audit log on the
Workspace page. Give people who only inspect workflows and runs a read-only grant.

```sh
orcheo grants apply viewer --permission read --token-env VIEWER_TOKEN
```

Pausing and resuming execution from the console needs nothing on the host. The
worker keeps running while execution is paused and picks up queued runs once it
resumes. If it started during a pause, it also checks for interrupted runs
every 30 seconds until it can recover them after resume, even with no queued
work. An interrupted write may have an unknown outcome. Inspect its destination
before submitting a new run. The console's compatibility check is
`orcheo runtime check` and has the same requirements: execution paused and the
worker service stopped, because the
check takes the host's execution slot. Stop it with
`systemctl stop orcheo-worker@<workspace>` and start it again after resuming.
Connections files, package registration, server approval, loss acknowledgment
and setting an actor's token to a chosen value stay in the CLI. A browser can't
hold whole numbers beyond ±9007199254740991 exactly, so the console refuses
them; an agent or the HTTP API can send such inputs.

The publish page keeps what you haven't published until the tab is closed or
reloaded. If someone else publishes meanwhile, your draft stays on the revision
it was written against until you choose to build on the new one. **Discard
draft** starts again from the head. A form for a trigger, a connection's tools
or a user's access saves nothing if someone changed those settings after you
opened it; open it again and repeat your change.

## Sign-in by email

People can sign in to the console, and approve agents, with a one-time code
sent to the email address on their grant. To limit this to your organization's
addresses, set `ORCHEO_EMAIL_DOMAINS`, a comma-separated list such as
`example.com`; subdomains must be listed themselves. If this list, a
`ORCHEO_SMTP_*` setting or `ORCHEO_PUBLIC_URL` can't be read, `orcheo serve`
stops with `SERVICE_CONFIGURATION_REQUIRED` naming the setting, and
`orcheo doctor` reports it. Add an address to a grant, with or
without a token:

```sh
orcheo grants apply ada --permission read --permission publish --permission execute --permission administer --email ada@example.com
```

Once an administrator can sign in, they add everyone else on the Workspace
page.

The production install wizard and development launcher can configure SMTP
interactively. For an existing production installation, set the
`ORCHEO_SMTP_*` variables and `ORCHEO_PUBLIC_URL` in the workspace's
environment file (see `workspace.env.example`) and restart the API. With
`ORCHEO_SMTP_HOST` set, the console offers only email sign-in, so give each
person's grant an address first. Grant tokens still work for the CLI,
`orcheo mcp` and the API. Without it, the console offers only token sign-in. For local
development only, `ORCHEO_AUTH_LOG_CODES=1` writes codes to the API's
standard error instead of sending them.

With `ORCHEO_SMTP_TLS` set to `starttls` (the default) or `ssl`, the API sends
only to a mail server whose certificate is valid for `ORCHEO_SMTP_HOST`.
Otherwise no code arrives, and the API logs `could not send a sign-in code:
SSLCertVerificationError`. For a relay with a certificate from a private CA,
add the CA to the host's trust store (on Debian or Ubuntu, copy it to
`/usr/local/share/ca-certificates/` with a `.crt` name and run
`update-ca-certificates`), then restart the API. `SSL_CERT_FILE` in the
environment file also works, but it names the CA file for every connection the
service makes, remote servers included, so that file needs the public roots
too.

A code has six digits, expires after 15 minutes, works once and allows five
tries. The API answers a request for a code, and a wrong code, the same way
whether or not the address has a grant, and it limits requests per address
and per client address. Behind a reverse proxy, set `ORCHEO_TRUST_PROXY=1` so that the limits
use the `X-Forwarded-For` address the proxy adds. Never set it when clients can
reach the API without the proxy.

Signing in starts a session: an access token valid for up to 15 minutes, renewed
by the console with a refresh token that changes on every use. The session ends
after 7 days by default, when you sign out, when the grant's email or token changes (a
token changed on the Workspace page ends only what the old token approved), or
when history is recovered from a backup. It always acts with the grant's
current permissions. The database stores only digests of codes and tokens.
The console can recover a lost refresh response by retrying with the same
proposed replacement pair while it is still current. Other replays revoke the
session. Agent OAuth sessions retain strict replay detection.
To change the absolute lifetime for new console sessions, set
`ORCHEO_CONSOLE_SESSION_DAYS` in the workspace environment to a whole number
from 1 to 30 and restart the API. Refreshing does not move the deadline;
existing sessions keep their original deadline. An invalid setting stops the
API and is reported by `orcheo doctor`. Agent sessions use a separate lifetime.
The absolute deadline bounds the lifetime of a copied session even when the
console is used regularly. A grant token remains valid until the grant token
is changed or removed; signing out clears its browser copy.
The console requires Web Locks in a secure browser context to coordinate
renewal and sign-out across tabs. Use HTTPS or localhost. Network failures retain
the session for retry. A refused refresh clears it. Signing out while offline
clears browser credentials, but server revocation may be unconfirmed.
After an upgrade, the first tab to migrate an old tab-local sign-in supplies
the shared session. Existing shared sign-ins take precedence.
Once migration or an explicit sign-in or sign-out has occurred, old tabs
cannot restore their previous credentials. Sign in again if needed.
Changing sign-in in another tab stops requests waiting for renewal, discards
responses from the earlier sign-in, and clears that tab's remembered run inputs.
Run inputs are bound to an opaque sign-in
identity; older remembered inputs are discarded on upgrade. Submit the action
again if it is still needed.
Near the deadline, the console uses a short lived access token until the API
refuses it, then attempts one renewal. Once the deadline passes, sign in again.

## AI agents

Agents connect to the MCP server at the API's `/mcp` endpoint with OAuth, or
run `orcheo mcp` with a token, as the [README](../README.md#mcp-server)
describes.

Both transports expose the read-only `orcheo://dialect` resource. Agents
can read it without workspace permissions for workflow syntax, graph rules and
examples, then use `search_nodes` and `show_node` to inspect available tools.
Workspace events still require read access. MCP discovery lists the preferred
workflow tool names and their deprecated recipe aliases. Each alias has the
same permissions and behavior as its workflow counterpart.

With OAuth, the API is also the authorization server. A client discovers it
from the `401` answer at `/mcp`, registers itself, and sends a person to the
console to sign in and approve it with some or all of their permissions. The
person, or an administrator, disconnects it on the Workspace page or with
`orcheo agents disconnect <id>` (`orcheo agents list` shows the IDs). Agent
access tokens last 15 minutes and work only at `/mcp`. Refresh tokens last 30
days and change on every use; replaying an old one ends the agent's access.
Set `ORCHEO_PUBLIC_URL` to the address agents and browsers use. Plain HTTP is
accepted only for loopback, so remote agents need the TLS reverse proxy.
Approve only clients you are connecting yourself, since a client names itself.

`orcheo mcp` reaches the API at `ORCHEO_URL`, like the CLI, so run it on the
host or through the same SSH tunnel or proxy. Give each agent its own grant
with only the permissions its job needs.
An authoring agent needs read and publish. An agent that also runs workflows
needs execute, and each of its runs that writes still needs the approval for
that exact revision. Grant administer only to an agent you trust to pause
execution and run compatibility checks.

```sh
orcheo grants apply agent --permission read --permission publish --token-env AGENT_TOKEN
```

Set the token in the agent's environment, not in a committed configuration
file. The API checks the grant on every call, so revocation takes effect on
the agent's next call. The stdio server works out its tool list from the
grant once, at startup, so restart the agent's MCP server after changing the
grant to update the list. The HTTP endpoint lists tools from the caller's
current permissions on each request.

### Notifications

When a run reaches a final state, or a trigger pauses itself, Orcheo records
an event in the same transaction: the workflow, revision, run and trigger IDs,
the state, and for a run that didn't succeed the failed step and its
diagnostic code. Events never hold inputs, outputs or credentials, reach only
callers with read access, and are kept for 30 days. An agent maintaining
workflows reacts to them:

- Over HTTP, a client that speaks MCP 2026-07-28 subscribes to the resource
  `orcheo://events` with `subscriptions/listen` and is notified within five
  seconds of a visible failed, unknown or cancelled run or a paused trigger.
  Successful runs remain in the history and do not send an update. The client
  then calls `list_events` with the cursor it last saw.
- In Claude Code, `orcheo mcp --channel` also forwards those actionable events
  into the running session as channel messages. Channels are a research preview, so
  start the session with
  `MCP_PROTOCOL_NEGOTIATION=legacy claude --dangerously-load-development-channels server:orcheo`.
- Any client calls `list_events` with its cursor, waiting up to 60 seconds
  for the next event, and catches up after reconnecting.

Scripts read the same events with `GET /events?after=<cursor>&wait=30` or
follow `GET /events/stream`, a server-sent event stream that resumes from
`Last-Event-ID`. After a restore, a cursor from before it fails with
`EVENT_CURSOR_STALE` and the first cursor of the new history, so a client
rereads instead of skipping events.

Run the usual `orcheo migrate --json` during upgrade to create the index used
for notification lookups on existing event history.

## The browser server

Every workspace has a `browser` connection that reads public web pages. It
ships with Orcheo, so it has no profile, connections file or approval: the
worker starts it for a run that calls it. Run `orcheo browser install` once,
and again after an upgrade that changes the Playwright version. Until then its
tools fail with `BROWSER_NOT_INSTALLED` and `orcheo doctor` warns. To keep
Chromium somewhere else, set `PLAYWRIGHT_BROWSERS_PATH` both for that command
and in the workspace's environment file.

Where a revision calls the browser, `orcheo runtime check` starts Chromium in
the API's process. If it doesn't start, the check blocks those revisions and
names the problem under `browser`. Until a check passes, no revision that
calls the browser can run, one published since included. Fix the problem, then
run the check again.

The name `browser` is now Orcheo's. A connection of yours that already has the
alias keeps it, and workflows can't call the bundled server while it does. To
free the name, rename a remote connection in the console, or have a host
administrator remove a local one. Workflows then reach a renamed connection by naming its new alias with
`connection=`. If its package is `browser` too, `orcheo nodes search` and
offline validation list Orcheo's tools under that package and not the
connection's own. Have a host administrator remove it and add it again to give
it another package name.

Existing local connections retain their registered contracts even when the
version matches a bundled one. `orcheo doctor` warns with
`PACKAGE_NAME_IN_USE` for a conflicting version. Search with
`orcheo nodes search browser --json`, then inspect the desired result with
`orcheo nodes show browser.read_pages --manifest-digest <digest> --json`
using its `manifestDigest`. Agents can pass the same digest as
`manifest_digest` to `show_node`. If migrating a local connection to the
built-in server, review its workflows and publish new revisions as needed.

Workflows call `browser.read_pages` for a page's title, text, links, meta tags
and JSON-LD, and `browser.run_script` to run a literal script in each page and
return what it returns. `orcheo nodes show browser.run_script --json` gives the
arguments. A page too long for its 500 kB result is cut by `read_pages`, which
sets `truncated`. The [design](../project/design.md#the-bundled-browser-server)
lists what the browser refuses: anything but `GET`, `HEAD` and `OPTIONS`,
private, site-local and reserved addresses and Azure's platform address, ports
other than 80 and 443, WebSockets and downloads.

Use URLs without embedded credentials. Addresses with userinfo are rejected,
and returned URLs have userinfo removed.

Both tools require write approval for the exact revision. An address built
from run state reaches that site, and a script given `arg` can send it to any
public host, as can the page it runs in. Review the addresses, scripts and
data sources before approving the write set in the revision preview. Existing
revisions using the earlier built-in browser policy are blocked. Resolve the
browser steps with a pin refresh, update any explicit version to 1.1.0, and
publish the newly reviewed revision with passing fixtures. Update triggers to
the new revision and its approval as well. An administrator can't disable or
remove the `browser` connection; where Chromium was never installed, its runs
fail.

It opens pages nobody has reviewed. The server is confined by bubblewrap with
read-only system, Python and application files, but shares the host's network,
so keep a password on PostgreSQL over TCP and on anything else that listens on
loopback. Chromium adds its own sandbox around each page where the host allows
it; `orcheo doctor` reports `BROWSER_SANDBOX_UNAVAILABLE` where it doesn't, as
on an Ubuntu host whose AppArmor rules restrict user namespaces. It goes
without only when Chromium itself says the host refuses the sandbox. Any other
failure to start, or a start that takes over 30 seconds, fails that call, and
`orcheo doctor` reports
`BROWSER_START_FAILED`, as it also does where the service account can't read
Chromium's directory: check the system libraries, then access to the
installation and to `PLAYWRIGHT_BROWSERS_PATH`. The worker
unit allows 2 GB and 512 tasks for the browser, and the API unit 1.5 GB and
512 tasks, for the runtime check. A page that needs more memory than the worker
has should fail alone: the unit sets `OOMPolicy=continue`, so that the kernel
ending one of the browser's processes doesn't stop the worker. The
[Linux browser verification](../project/evidence/browser-linux-2026-12-27.md)
records a successful isolated cgroup OOM drill.

## Built-in filesystem and inference servers

The built-in browser, filesystem and inference processes use the pinned
official Python MCP SDK. Install the runtime with its committed lock file.
After upgrading, run the usual runtime check before resuming execution.
The advertised tool schemas and fingerprints are unchanged, so this migration
alone does not require workflow pin refreshes. Successful replies may include
the standard `isError: false` field.

Every workspace includes `filesystem` and `inference` under **Local servers**.
They need no server profile, package registration or connection file.
The worker starts a server only when a run calls it. Both expose write tools
that require revision-specific approval.

Filesystem writes directly under `/exports` in the workspace's private
`<ORCHEO_STATE_DIR>/<workspace>.exports` directory. It is created on first use
by the worker, with mode 0700. The built-in policy allows `.md`, `.txt`, `.json`
and `.csv`. The process has no network and only its workspace export directory
is mounted writable. Existing local filesystem connections remain available
under their existing aliases for custom export directories or policies.

For inference, create an OpenAI API key under **Workspace → Secrets**, then
choose **Bind secrets** on the built-in inference connection in **Connections**.
The key is passed only to that workspace's server process. The default uses
Decisions with a Responses fallback for unavailable models or endpoints. See
the [inference guide](inference.md) for tool limits and data handling.

After upgrading, pause execution and run `orcheo runtime check --json` before
resuming. The check uses synthetic inference and a disposable export directory.
Existing local connections keep their aliases. If a local connection already
uses `filesystem` or `inference`, rename it with `connections apply` to free
the built-in alias. Refresh and review policy pins when switching workflows to
the built-in connection, publish replacement revisions, and re-point affected
triggers. Existing revisions keep their original connection IDs.

Legacy local connections retain their package recommendations and pinned
manifests, including versions that share a number with a built-in package.
The built-in connection always uses its shipped contract.
An existing remote can also own one of these aliases. Rename it in Connections
to restore built-in tool discovery; search hides the shadowed tools until then.

## Scoped event listing adapter

The `upsert_listing` server is maintained in the standalone
`orcheo-gathereasy-mcp` project. It uses local stdio. Follow its README to
install the SQL and restricted database login, create a local connection
secret on the Workspace page, and register the server with its saved
registration script. The secret value is the PostgreSQL DSN; the worker
receives it as `EVENT_STORE_DSN`.

For an existing installation, pause affected workflows, review the new
contract and refresh the tool listing before resuming. If a dispatched
write loses its reply, inspect the authoritative row and reconcile before
retrying. The database allowlist does not establish content rights.

## Integrated mailbox tools

Enroll a direct Stalwart connection as described in [Direct Stalwart mail](stalwart.md).
The agent sees enabled mailbox operations with read access and write operations
with execute access as well. Each call names a workspace connection ID.
Write previews return a signed approval for the exact arguments and resolved
recipients. Review both with the user before submitting the approval and
request key. Reconcile unknown outcomes before using a new key.

Previously enrolled external adapter connections remain available for reviewed
workflows. The standalone hosting command has been removed. See the
[legacy migration guide](mail-adapter.md) for retiring an external installation.

## Remote MCP servers

Workflows can call the tools of remote MCP servers, such as Linear, Gmail or
Supabase, that speak Streamable HTTP. Administrators can manage remote
connections in the console or through Orcheo MCP. Sign in or enter access
tokens on the console's Connections page. Connections can also be declared
from the host, as below.

Connections shows each alias, provider or host, status and tool count.
Select **Details** to inspect and copy the full URL or IDs and see the
sign-in method and disabled tools. **Tools** opens the stored catalog.
Administrators can use **Refresh tools** to list the server again and review
the changes and affected published steps on the card. Use **…** for rename,
disconnect and remove; consequential changes still show their confirmation
and impact. Required sign-in and token replacement appear on the card.

### Supabase persistence

Before enabling persistence, review the [Supabase contract](../project/supabase-persistence-contract.md).
ORCH-137 supports the scoped URL options `project_ref`, `read_only=true` and
`features=database`. Use the approved project reference and verify the
project scoped grant and required read tools before enabling inspection.
Keep inspection disabled until verification is complete. Do not drop the
options or use an unscoped URL. Do not enable
`execute_sql` as a workflow write. Writes require a separately reviewed typed
interface and restricted function credential with lifecycle and idempotency
enforcement. This contract does not install or enroll such an interface.
If a dispatched write is unknown, reconcile its operation key against the
authoritative database before considering a new approved attempt.

### Connection setup

Through MCP, use `list_connections` for IDs and `list_connection_tools` for
the recorded tools of a remote connection. With administer permission, use
`probe_remote_server` and `add_remote_connection` to add a server.
The add tool detects the sign-in method by default. Supply `auth` as
`oauth` or `token` to declare a connection without contacting it, then
complete sign-in in the console. Never pass credentials through MCP.
New connection URLs cannot contain fragments or user information. Query options
are accepted only for these hosted endpoints:

- `https://mcp.cloudflare.com/mcp?codemode=false` disables Code Mode.
- `https://mcp.supabase.com/mcp?features=database&project_ref=abcdefghijklmnopqrst&read_only=true`
  selects the database feature and read only mode. Replace the example project
  reference with your 20 character lowercase letter or digit project reference.
  Each of these three options is optional and may appear once.

Use the same URLs in the console, MCP or `connections apply`. Other options,
including tokens and `skip_elicitations`, are refused. Reviewed options are
shown in connection views and sorted for identity. Changing options requires
a new connection and revision; sign in separately and review its tool policy.
OAuth requests use the full scoped URL. Scoped connections refuse redirects
that change the path or query. Views omit unreviewed legacy queries. Rotate
any credentials previously included in a URL and replace that connection.
Use `update_remote_connection`, `refresh_remote_connection`,
`disconnect_remote_connection` and `remove_remote_connection` to manage it.
For changes that block revisions, review a `dry_run` and pass its
`impactDigest` as `accept_impact` to apply the change.

Generic remote connections do not authorize mailbox access. For direct mailbox
access, follow [Direct Stalwart mail](stalwart.md).

Set `ORCHEO_CREDENTIAL_KEY` in the workspace's environment file first, and
restart the API, worker and Beat. It encrypts sign-ins and access tokens, kept
apart from the payload key; back it up with it. The host needs outbound
HTTPS to each server and its authorization server. Plain HTTP is accepted
only for servers on the host itself, and only such a server may send its
sign-in to an address on the host.

To add a server, choose **Add remote server**, enter its URL and choose
**Check server**. Orcheo finds how it signs in:

- **OAuth.** After adding it, your browser goes to the provider and returns
  to `https://orcheo.example.com/connections/oauth/callback`, and the
  console tab that started the sign-in finishes it. Orcheo identifies itself
  with the client metadata document it serves at
  `https://orcheo.example.com/oauth/client-metadata.json`, or registers
  dynamically when the provider doesn't accept metadata documents. For a
  loopback deployment, Orcheo also prefers dynamic registration when available.
  GitHub is supported through a manually registered client, as below.
- **Access token.** A server that requires authorization but publishes no
  OAuth metadata takes a token, which is encrypted and sent only to it.
- **None.** The server is listed at once.

GitHub's server, `https://api.githubcopilot.com`, needs a GitHub App that you
register. Without one, its sign-in fails with
`CLIENT_REGISTRATION_UNSUPPORTED`.

1. In your account's or organization's developer settings, create a GitHub
   App. Set its callback URL to
   `https://orcheo.example.com/connections/oauth/callback`, turn the webhook
   off, and give it only the repository permissions your workflows need:
   read-only **Contents** is enough to read releases. Keep user tokens
   expiring, which is the default.
2. Install the app on the repositories Orcheo may reach.
3. Generate a client secret, set `ORCHEO_GITHUB_CLIENT_ID` and
   `ORCHEO_GITHUB_CLIENT_SECRET` in the environment file, and restart the API
   and worker.

For release exports, use the same hosted connection with read-only **Contents**.

For OAuth PR triage, give the app read access to **Pull requests**,
**Checks** and **Commit statuses**, and install it on the intended
repositories. Add the remote server at `https://api.githubcopilot.com/mcp/`
with package `github_oauth` and alias `source`, then sign in. The hosted
listing must include `list_pull_requests` and `pull_request_read` with
the required methods and pagination parameters, and both tools must declare
a true read-only hint. When available, the catalog
also lists `github_oauth.triage_list_pull_requests`,
`github_oauth.triage_get_checks` and `github_oauth.triage_get_reviews`.
Use the [OAuth triage workflow](../project/examples/pr_triage_oauth.py) with
an authorized Linear connection named `tracker`. No personal access token
is needed. Disable `github_oauth.list_pull_requests` or
`github_oauth.pull_request_read` to disable the corresponding aliases too.
For a separate test instance, register its own callback URL and configure
its GitHub App credentials in that instance's environment.

Then add the server, or sign in to a connection declared with
`auth = "oauth"`. A connection keeps the way it signs in: one declared with
`auth = "token"` stays so, and switching means adding another under a new
package name.

Name the server's package, which workflows call as `package.tool`, and its
alias. Every tool the server lists is available; uncheck any you don't want
used. A tool is a write unless the server marks it read-only, and a run of a
workflow that uses it needs a write approval.

Remote connections can also be declared in the file that
[`orcheo connections apply`](#curate-server-builds) reads, for example to
review them with the local ones. Give each a new ID from
`orcheo connections new-id`:

```toml
[[connections]]
kind = "remote"
id = "conn_..."
alias = "linear"
package = "linear"
url = "https://mcp.linear.app/mcp"
auth = "oauth"    # or "token" for a server that takes an access token
enabled = true
```

`disabledTools = ["linear.delete_comment"]` is optional. The file holds no
credential, and applying it contacts no server. Afterwards, on the
Connections page, choose **Sign in** for an OAuth connection, or **Replace
token** to enter a token. Until then the connection lists no tools, workflows
can't be resolved against it and `orcheo doctor` reports `SIGN_IN_REQUIRED`.
The console makes every later change: applying the same entry again changes
nothing, and a different one is refused with `REMOTE_CONNECTION_IN_CONSOLE`,
so update or remove it in the file.

A server whose tools take more than 8 MiB, as listed or once their schemas'
references are filled in, can't be added or refreshed
(`MCP_TOOL_LIST_LIMIT`).

Cloudflare endpoint mode at `https://mcp.cloudflare.com/mcp?codemode=false`
allows up to 10 MiB per HTTP MCP envelope. Other remote endpoints retain the
2 MiB limit. Application payload limits still apply, and the larger envelope
does not enable R2 uploads. Verify the provider's tool contract, byte source,
permissions and response before configuring an upload workflow. See the
[R2 transfer contract](../project/r2-transfer-contract.md).

A tool that the protocol has clients refuse, for an invalid `x-mcp-header`
annotation in its input schema, isn't listed. The API or worker log names it
in a `Left out tool` warning; the server's provider has to correct it.

```python
create_issue = tool("linear.create_issue")
```

Remote tools take no `version`. Resolving a workflow pins each step to the
server's tool list as Orcheo last read it. Validation, publication, fixture
tests and runtime checks use that stored list and never contact the server.
Before each call, Orcheo checks that the tool's schema and read-only hint
still match the pin. If the server changed them, the step fails with
`TOOL_CONTRACT_CHANGED` before anything is sent; resolve the workflow again,
refreshing that step's pin, and publish. A change to a tool the run doesn't
use doesn't stop it. **Refresh tools** on the connection shows which published
steps a change affects.

A tool whose schema takes more than five seconds, or more than 224 MiB of
address space, to check a value against fails with `SCHEMA_CHECK_LIMIT`. Before
a call, nothing is sent. On a reply, the step stays succeeded and the run fails.

Keep Beat and the worker running for background OAuth refresh. Beat queues a
scan every 15 seconds and the worker processes up to five due connections per
scan. Refresh begins in the last half of the provider's token lifetime, at
most five minutes before expiry. Tokens with lifetimes of 30 seconds or less
or without a reported expiry use on-demand refresh. A busy worker can delay
scans. Temporary failures retain the sign-in and retry after 30 seconds,
doubling up to 15 minutes. A definitive OAuth refusal changes **Sign-in** to
**required** on the connection. Sign in again to recover. A provider can
expire or revoke a grant even when background refresh is running, so
interactive sign-in may still be necessary.

A late refusal from an older request leaves a replacement sign-in active,
even if the provider reused the access token. Check the current connection's
sign-in status before signing in again.

A background retry delay does not prevent a refused request from refreshing
the same sign-in on demand when the provider recovers.

If a refresh or reauthorization replaces the prepared credential before the
HTTP request starts,
the step fails with `MCP_VERIFICATION_INVALIDATED` and `sent: false`. Submit a
new run after the sign-in is ready. If a write may have been sent and its
outcome is `unknown`, check the destination before submitting another run.

If **Sign-in** is **required** after a credential key change, run
`orcheo doctor --json` to check the credential key. Restore the original key
when possible. If it is lost, revoke the affected grant directly at the
provider, then **Disconnect** the connection and sign in again. For a static
token, revoke it at the provider, disconnect, then replace it. Enable the
connection afterward if it is disabled. Orcheo cannot revoke an unreadable
grant and reports revocation as unconfirmed when deleting its local copy.

Orcheo refreshes access tokens before they expire and once after a refused
request. If the provider refuses the refresh, runs that use the connection
fail with `SIGN_IN_REQUIRED` before sending; sign in again, and the same
revisions run. If the provider is down or rate-limits the refresh, the
sign-in is kept and runs go on using the current token while it has at least
ten seconds left. After that they fail with `PROVIDER_UNAVAILABLE` before
sending, and the next run works once the provider recovers. If the provider
issued no refresh token, runs use the access token while it has at least ten
seconds left, and then fail with `SIGN_IN_REQUIRED`. A write that was
sent and whose reply was lost, timed out, failed or was refused ends with an
unknown outcome and is never sent again; a trigger that started it pauses.
Check the provider before resuming.

When a server refuses an access token, for example because it expired or was
rotated at the provider, choose **Replace token** on the connection. Orcheo
lists the server with the new token first, so a refused one changes nothing,
and the same revisions run. A server added without sign-in that starts to
require it fails its steps with `MCP_UNAUTHORIZED`; to use it again, add it
under a new package name. A server whose tool schemas refer outside
themselves can't be listed, because Orcheo never fetches a reference.

**Disconnect** disables the connection, cancels pending sign-ins, revokes
its tokens at the provider when supported and deletes them locally. Revocation
is confirmed only when the provider accepts every token for the current and
deferred grants. If the console reports that the provider didn't confirm
revocation, revoke any remaining grants directly at the provider. A callback
or token replacement started before disconnect cannot restore the credentials.
Signing in again or
replacing the token, then choosing **Enable**, reconnects it. A sign-in started
after disconnect is preserved if cleanup is still waiting for a refresh.
If cleanup was interrupted, re-enabling the connection leaves **Sign-in**
as **required**. Sign in again to restore access, or disconnect again to
finish revocation and cleanup.
If an earlier sign-in finishes after cancellation, Orcheo revokes its tokens
when safe. When a replacement needs protection from provider wide revocation,
Orcheo keeps the canceled tokens encrypted and revokes them on disconnect or
removal with the replacement. Signing in again also keeps the previous OAuth
grant encrypted for revocation with the replacement. Orcheo checks prepared
credentials again before sending a call, so a disconnect blocks a call
prepared before the connection was re-enabled.
Disabling a tool, disabling the connection or disconnecting it blocks the
published revisions that use it, and asks you to accept that first.

**Remove** takes a remote connection out of the workspace for good. Local
servers are removed by host administrators using `orcheo servers remove`.
Removal can't be undone. First it lists the
published revisions that will never run again and the triggers on them, which
pause when they next fire. It then deletes the connection's sign-in or token,
after revoking a sign-in at the provider, and frees its alias and package
name. The connection record and tool snapshots are deleted after cleanup.
Past runs and revisions stay readable. To run an affected workflow again,
resolve it with `refresh_steps` against another connection and publish.
`orcheo doctor` warns while a workflow's head revision still uses a removed
connection. For a connection that a connections file declares, delete its
entry too, or the next `orcheo connections apply` is refused.

If Orcheo stops in the middle of a removal, the connection is gone from the
console but its sign-in may still be stored and not revoked. `orcheo doctor`
then warns `CONNECTION_REMOVED` with the connection's ID. Finish the removal
with an administrator's token:

```sh
curl -X POST -d '{}' -H "Authorization: Bearer $ORCHEO_TOKEN" \
  http://127.0.0.1:5230/connections/<id>/remove
```

Adding, signing in, listing again, changing, disconnecting and removing are
recorded in the audit log. `orcheo doctor` checks that `ORCHEO_CREDENTIAL_KEY` reads
every stored sign-in, without contacting the servers.

## Agent reminders

The Celery scheduler fires reminders while agents are disconnected. Keep the
scheduler and worker running and apply migrations when upgrading. Reminders are
private to the actor who created them and the current workspace; read and
execute access are needed to create, edit or cancel, and read access to inspect.
Messages and delivery snapshots use the workspace payload key. Back up that key
with the same care as run payloads.

An agent can create several reminders with a schedule such as
`{"dtstart":"2030-01-01T09:00:00","timezone":"Europe/Amsterdam"}` or
`{"dtstart":"2030-01-07T09:00:00","timezone":"Europe/Amsterdam","rrule":"FREQ=WEEKLY;BYDAY=MO"}`.
The start is local time in the specified IANA timezone. Omitting the rule
creates a one-off reminder. After downtime, a recurring reminder records one
outstanding delivery and resumes after the current time. Cancellation stops
future firings; past deliveries remain available and are not automatically
pruned. If a recurring schedule becomes invalid after a timezone database
change, its last due delivery is retained and the reminder is marked invalid.
Update its schedule to resume it or cancel it.

MCP 2026-07-28 clients may use subscriptions/listen for
`orcheo://reminders/due`. An updated notification tells the client to read
the resource; it carries no message. The HTTP stream and stdio polling can
coalesce updates. Older clients, or clients without subscriptions, can call
list_due_reminders. After reconnecting, inspect the history to recover
missed notifications. Use its next_before cursor to page older deliveries.
Delivery sequence numbers and cursors are local to the signed-in actor and
workspace. Keep cursors with the authorization context that returned them.
Modern clients receive private, immediately stale cache hints for reminder
and event reads and for resource discovery. Keep cached responses scoped to
the authorization context.

## Versioned input defaults

Optionally place a JSON object beside the workflow source, using the same
stem. For example, `review.defaults.json` for `review.py` can contain
`{"owner":"acme","repo":"widget"}`. Declare both inputs and their constraints
in the Python workflow. Keep private configuration files outside the repository
and store credentials in connections. Defaults are visible to people and agents
with revision read access.

The CLI reads the companion automatically for offline validation, preview and
tests. Use `--defaults /path/to/inputs.json` to select another file. In the
console, enter the object under **Input defaults** on the publish page, then
check the workflow and optionally publish with passing fixtures. Agents supply the
`defaults` object to `resolve_workflow` before publishing its lock. Include
the desired defaults when resolving a new revision, even if they are unchanged.
Download the defaults with the source and lock from the revision page.

For literal-only tool arguments such as mail recipients, a direct string
input with a default is bound to the reviewed value at publication. It cannot
be overridden at run time. Edit the companion defaults and publish a new
revision to change the destination, then update the trigger.

The run form starts with the published defaults. Edit any value for that run
or choose **Reset to defaults**. Unchanged defaults retain their original JSON
values, including large integers. API and MCP callers can omit inputs that have
defaults. Supplied top-level values override them, including false, zero and
empty values when the schema permits. Inputs without defaults are required.
Schedules use fixed inputs over defaults. Webhook delivery mappings also
override defaults, and a name cannot be both fixed and mapped. Changing a
defaults file requires publishing a new revision and updating triggers to use
it. Existing revisions and runs retain their original values.

## Schedules and webhooks

Workflow source can declare several named triggers with `schedule()` and
`webhook()`. Import the names from `orcheo`. Calls may appear anywhere at
module scope, including after `workflow = graph.compile(...)`. For example,
given a workflow with `owner` and `repo` inputs

```python
schedule("daily", cron="0 9 * * *", timezone="UTC",
         inputs={"owner": "acme", "repo": "product"})
webhook("releases", inputs={"owner": "acme"},
        from_payload={"repo": "/repository/name"})
```

Calendar schedules also accept `dtstart`, `timezone` and an optional
`rrule`. Trigger names must be unique. Fixed and mapped inputs cannot share
a name. The compiler checks fixed values and input names, and the service
checks mapped values when a delivery arrives.

Open the published revision's **Triggers** tab and choose **Review activation**
or **Review promotion**. Authorize the revision's write steps to activate or
promote it. Publishing alone leaves live triggers on their existing revisions.
Promotion keeps the trigger ID, URL and active or paused state. If a
declaration is removed, manage its live trigger on the Triggers page. To
change a trigger's kind, delete the old trigger and activate the new one.

Declared webhooks accept a workspace API key with execute permission in the
`Authorization: Bearer <key>` header. Copy the URL from the trigger list and
configure the sender to send that header with its JSON body. The sender's key
can also access other workspace operations allowed by its permissions. The
run acts as the trigger owner with the stored revision approval. Revoked keys
and keys that lose execute permission cannot deliver. Only mapped fields enter
the workflow, so select fields carefully and keep credentials out of them.
Declared webhooks do not support delivery conditions. Use workflow logic for
business decisions.

Existing webhooks using HMAC or a dedicated bearer secret continue to work.
Their settings and secret rotation are available on the Triggers page.
Agents with execute access can use `activate_trigger` and `promote_trigger`
for declarations after reviewing the revision's write approval.

A trigger runs one published revision on a calendar or legacy cron schedule or on each verified
webhook delivery, acting as the person who created it. It stores that
revision's write approval, so creating one needs execute access; publishing a
new revision never moves it. Create schedules and webhooks with **New
trigger** on the console's Triggers page: choose the revision, its fixed
inputs and the schedule or webhook settings, review the write steps and
authorize them.

For a calendar schedule, choose **Calendar**, enter the first local date and
time and an IANA timezone, and optionally enter an RFC 5545 rule. Leave the
rule blank for one firing. For example, `FREQ=MONTHLY;BYDAY=1MO` runs on the
first Monday of each month. The start must match the rule. `COUNT=12` limits
the number of firings, or `UNTIL=20271231T235959Z` sets an inclusive UTC
end. The two limits cannot be combined. Daily, weekly, monthly and yearly
rules are supported with intervals up to 366. See the [design](../project/design.md#schedules-and-webhooks)
for supported fields and bounds.

For weekly rules with `BYSETPOS`, positions in the first week are selected
from the dates on or after DTSTART. Subsequent weeks use the full week
starting on `WKST` (Monday by default).

A skipped local time or invalid date, such as 31 February, produces no
firing and does not count toward COUNT. A repeated local time fires once
at its first occurrence. An exhausted schedule has no next time. Calendar
evaluation is limited to 100 years from the start. Choose a new start if
that limit is reached. If the next occurrence exceeds the limit, the current
due firing is handled normally and the trigger pauses with `INVALID_SCHEDULE`.
If the firing queued a run, that run may still execute. The trigger shows it
as `drainRun`. Pause the trigger again to hold the queued run, or cancel it
before it starts to clear the drain permission. Beat can publish the accepted
run after a restart. Edit the schedule with a new start before resuming it.
If a schedule is repaired or paused while the scheduler handles an evaluation
failure, the scheduler rechecks it before applying an automatic pause.

Existing cron schedules remain available under **Legacy cron**. Select
**Convert compatible cron** when editing one to preserve its pending due
time and convert a simple daily, weekday or monthly expression. Expressions
that cannot be converted stay on cron. When both cron day fields are
restricted, a schedule fires on either. A field starting with `*`, such as
`*/2`, is unrestricted, so `0 9 */2 * mon` fires only on Mondays with odd
dates.

API clients can POST a schedule such as
`{"dtstart":"2027-01-04T09:00","timezone":"Europe/Amsterdam","rrule":"FREQ=MONTHLY;BYDAY=1MO"}`
in the `schedule` field of `POST /triggers`. Omit `rrule` for one firing.
The response includes `schedule.next` in UTC, or null when exhausted.
To convert a stored cron, PATCH `{"schedule":{"migrateCron":true}}` to
`/triggers/{id}`. MCP clients can use `dtstart`, `timezone` and optional
`rrule` with `create_schedule`, or `migrate_cron` with `update_trigger`.
Legacy clients can continue to send `cron` and `timezone`.

An existing webhook using a dedicated secret verifies each delivery with an HMAC-SHA256 signature of the body,
as GitHub sends, or with the secret as a bearer token. The console can't create
one; an API client can, with `POST /triggers`. **Rotate secret** shows a new
secret once, with the payload URL
`https://orcheo.example.com/hooks/<trigger>`. A webhook created with **New
trigger** takes a workspace API key instead, as declared webhooks do.

A webhook takes workflow inputs from JSON pointers into each delivery, merged
with its fixed inputs; take destinations and other consequential values from
fixed inputs, since anyone who can make the sender emit a delivery chooses
the mapped values. On a webhook with its own secret, conditions select which
deliveries run; one that takes a workspace API key has none. **Preview
delivery** shows what a sample delivery would produce without starting a run.
Each delivery ID starts at most one run, so a sender's retries are safe.

To limit new runs, set the webhook's **Rate limit** and **Rate window** in
the trigger settings, or declare them in the workflow source:

```python
webhook("forms", from_payload={"message": "/message"},
        rate_limit={"requests": 20, "window_seconds": 60})
```

The API also accepts `"rateLimit":{"requests":20,"windowSeconds":60}`
in the `webhook` object. Limits apply per trigger across all API instances and
both webhook URLs. The rolling window counts runs started, including those
since completed or cancelled. A retry of a started delivery does not consume
another slot. Invalid, nonmatching and refused deliveries do not count. At the
limit the sender receives `429`, code `WEBHOOK_RATE_LIMITED` and a
`Retry-After` header in seconds; retry with the same delivery ID afterward.
The queue limit still applies independently. Omit the rate limit for no limit
on starts. For a declared webhook, publish and promote a revision to change
its rate limit. Editing a limit retains the recent firing history.

Workflow declarations can set `delivery_header="X-Delivery-ID"`. Send a
fresh ID for each new event and reuse it for retries of that event. Without
the header, Orcheo identifies deliveries by their body digest. Declared
webhooks use workspace API keys with execute permission. Activate or promote
the declaration from the workflow's Triggers tab after reviewing the revision.

The console copies a named URL for declared webhooks, such as
`https://orcheo.example.com/w/acme/hooks/homepage-mailer/forms`. Omit
`/w/acme` for a single-workspace deployment. The URL is predictable from the
workflow and declaration names and starts accepting deliveries only after
activation. Promotion preserves it, and pausing blocks deliveries. Deleting
the trigger releases the name. A later activation can reuse it, so disable
the sender before deleting or reusing the name. The ID-based URL remains
available for existing integrations.

A trigger pauses itself, and records a `trigger.paused` event, when one of
its runs fails or ends with an unknown outcome, when its revision can no
longer run, when its owner loses execute access and when a loss is
acknowledged. A run queued under a former owner who has since lost execute
access fails with `ACCESS_REVOKED` without pausing it. While a trigger is
paused, the runs it has queued wait, and the worker goes on with other runs.
Read the run that paused it before choosing **Resume**: a run with an unknown
outcome may have written, and the queued runs start once the trigger resumes,
so first cancel, on their run pages, those that shouldn't. Deleting a trigger
cancels its queued runs. **Edit** changes a trigger's fixed inputs, schedule
or webhook mapping. **Re-point** moves it to another revision with that
revision's write approval, can change those settings with it, and resumes it.
**Firings** lists what each firing did; firing records are kept for 30 days.
Whoever creates a trigger, re-points it, changes its inputs, schedule or
webhook mapping or rotates its secret becomes its owner, and its firings run
as them. Agents can create schedules and pause, resume, re-point and delete
any trigger, but never see a webhook secret.

## Runtime and server updates

Custom nodes accept Unicode JSON, including characters outside the BMP. If a
run reports `NODE_OUTPUT_LIMIT`, reduce the result size and publish a tested
revision. The 64 KiB limit includes JSON escapes and the result envelope.
`NODE_LIMIT` indicates an input, time, memory or computation limit; costly
computation or traversal can reach it before the output size is known.
The runner allows 80 million fuel units for inputs above 4,096 canonical JSON
bytes and 20 million for smaller inputs. The time and memory limits remain
the same for both.
Invalid JSON results are reported as `NODE_INVALID_RESULT`; check the node's
return value and annotation with a synthetic fixture.

Install a new Orcheo build or a patched server build with execution paused.
Run local `orcheo` commands as in [Installation](#installation).

1. **Pause execution.**

   ```sh
   orcheo workspace pause --json
   ```

2. **Stop Beat and the worker** and confirm with `systemctl status` that the
   worker's entire cgroup is gone.

   ```sh
   systemctl stop orcheo-beat@default
   systemctl stop orcheo-worker@default
   systemctl status orcheo-worker@default
   ```

3. **Install the candidate.** For a new Orcheo build, update `/opt/orcheo` and
   run `uv sync --locked --no-dev`. Then update what that leaves as it was:

   - **The systemd units.** Copy [orcheo-api@.service](orcheo-api@.service),
     [orcheo-worker@.service](orcheo-worker@.service) and
     [orcheo-beat@.service](orcheo-beat@.service) over the installed ones,
     keeping any changes of your own, then run `systemctl daemon-reload`. Old
     units keep their old memory and task limits, which can be too low for the
     [browser server](#the-browser-server): the worker runs it, and the API
     starts it for `orcheo runtime check`.
   - **The browser server.** Run these as in [Installation](#installation),
     step 2. A host that has never run it needs all three:

     ```sh
     sudo apt-get install -y libatomic1
     sudo /opt/orcheo/.venv/bin/python -I -m playwright install-deps chromium
     /opt/orcheo/.venv/bin/orcheo browser install
     ```

   For a patched server build, install its reviewed artifacts and profile.
4. **Restart the API** after a new Orcheo build, migrating first, and after
   changes to existing profiles, which the API and worker read at startup.
   Execution stays paused. Skip the API restart only for a server build that
   leaves the profile file as it was.

   ```sh
   orcheo migrate --json    # after a new Orcheo build
   systemctl restart orcheo-api@default
   ```

   On a [hosted database](#hosted-databases) with a web API, check its roles'
   privileges again after migrating.

5. **Check compatibility.** Run the compatibility check with the active
   profiles. To approve a compatible patched server build, hash its artifacts
   and approve that exact digest.

   ```sh
   orcheo runtime check --json
   orcheo build-digest <profile> --json
   orcheo servers approve <profile> --build <digest> --json
   ```

   An approval that the running API's profiles can't produce is refused with
   `SERVER_BUILD_MISMATCH` or `SERVER_PROFILE_MISSING`: restart the API as in
   step 4.

6. **Check the host** with `orcheo doctor --json`. No check should fail,
   `browser` should pass rather than warn unless you don't use it, and
   `recipes` should list no blocked head that you mean to run.
7. **Resume and start the worker and Beat.** Beat loads the current profiles
   at startup and must be started after every update.

   ```sh
   orcheo workspace resume --json
   systemctl start orcheo-worker@default
   systemctl start orcheo-beat@default
   ```

Triggers can stay as they are meanwhile. Their firings and deliveries are
refused while execution is paused, and recording that doesn't disturb a check.
A revision published or a connection changed during a check does: run it again.

The runtime check runs the raw MCP contract cases and stored revision
fixtures, including affected disabled connections. A failing combination
blocks execution without changing the revision's pins. Approving a server
build records contract and fixture evidence for the candidate combination and
reports blocked revisions. Retain identical contract fingerprints for
compatible patches. Before you resume, `orcheo doctor` reports a connection
whose installed artifacts differ from its approved build as
`SERVER_BUILD_MISMATCH`, a payload key that doesn't match stored data and the
workflow heads that still can't run with the installed runtime and builds.

A new build may need a newer database schema, which step 4 applies. Schema 6
keeps sign-ins and agent connections, so nobody has to sign in again.

**Rolling back.** `orcheo migrate` has no reverse, and an older build's
`orcheo doctor` fails a newer schema with `SCHEMA_NEWER_THAN_BUILD`. Schema 6
only adds to schema 5, so a database upgraded from it still serves a version 5
build: follow the steps above with that build and accept that one failed check
until you upgrade again. Don't restore a database backup just to undo a
migration; that discards everything written since.

Run payloads are encrypted using `ORCHEO_PAYLOAD_KEY`. Finalized inputs and
outputs expire after the configured retention period when the worker processes
the hourly maintenance task. Run IDs, request hashes and safe outcomes remain
available. Provider
errors, stderr and intermediate tool values are excluded from routine run
inspection.

## Interrupted runs, backups and restoration

Use PostgreSQL base backups and continuous WAL archiving, with a retention
period that allows replay to the independent history head. Test the restore
procedure on an isolated copy of the database. Protect state and database backups against disk or host loss. A shared disk
puts both in the same failure domain. Keep a recoverable state head and
verify it against the restored database before resuming. Keep the payload
key backup secure and separate.

### Restore checklist

1. **Pause execution** if the API still answers.

   ```sh
   orcheo workspace pause --json
   ```

2. **Stop Beat and the worker** and confirm with `systemctl status` that the
   worker's entire execution group is gone.

   ```sh
   systemctl stop orcheo-beat@default
   systemctl stop orcheo-worker@default
   systemctl status orcheo-worker@default
   ```

3. **Stop the API** and quiesce every other session that writes to the
   database.

   ```sh
   systemctl stop orcheo-api@default
   ```

4. **Restore the database.** Restore the base backup and replay the retained
   WAL, as far as it goes. Use the workspace's original payload key.
5. **Check the host** with `orcheo doctor --json`, as in
   [Installation](#installation). The `history` check passes when the
   restored database reaches the exact head that the state volume records.
   `HISTORY_UNVERIFIED` means it doesn't: recover that precise head from
   backups and WAL and check again. If it is irretrievable, continue anyway;
   step 7 records the loss. `PAYLOAD_KEY_MISMATCH` means the wrong key.
6. **Start the API.** Execution stays paused. Inspect the recovery status on
   the console's Workspace page.

   ```sh
   systemctl start orcheo-api@default
   ```

7. **Acknowledge irretrievable history,** only if the complete history can't
   be recovered:

   ```sh
   orcheo workspace acknowledge-loss --reason "Describe the lost history and reconciliation" --json
   ```

8. **Reconcile.** Review current connection policies and access grants.
   Inspect the destination of every run whose outcome is `unknown`, which the
   console's Runs page lists under that state, and reconcile possible external
   writes by hand.
9. **Resume and start the worker and Beat.**

   ```sh
   orcheo workspace resume --json
   systemctl start orcheo-worker@default
   systemctl start orcheo-beat@default
   ```

### How recovery is verified

A history head includes a random epoch and unique transaction ID as well as a
counter. Matching a counter alone cannot verify a restore. An external
pending reservation is finalized only when a fresh database snapshot contains
its exact epoch, transaction number and ID. A pending reservation with a
preceding or divergent database head remains paused. If the external volume
vanishes, the API treats the available database as unverified. Run
inspection by an administrator is marked as a restored snapshot; execution
stays blocked.

A state file that is there but can't be read, for example because its
ownership changed, fails operations with `HISTORY_STATE_UNREADABLE` and is
left as it is. Fix its ownership, permissions or disk and they work again;
systemd keeps restarting the worker until then, and there is no loss to
acknowledge.

The loss acknowledgment needs the worker and Beat stopped and other mutating sessions
quiesced. It establishes a fresh epoch and marks any queued, running or
unresolved restored run unknown. Keep the previous request key even after a
new epoch is available. If its run survived, an identical retry returns the
prior run; if its run was lost, retry is rejected.

An interrupted dispatch reservation represents a potentially dispatched write.
Inspect the destination and reconcile it manually before deliberately submitting
another run with a new key. Prior successful writes are preserved in run
inspection. An unknown write is never automatically replayed.

## Mailbox adapter

See the [legacy migration guide](mail-adapter.md) for existing external adapters.
The standalone adapter command is no longer distributed.

## Direct Stalwart mail

See [Direct Stalwart mail](stalwart.md) to register the `orcheo` OAuth client,
enroll by server URL, configure administrator policies and migrate existing
connections.

After mailbox confirmation, Orcheo discovers settings at the issuer's
`/mail/config-v1.1.xml` over verified HTTPS. It prefers SMTP STARTTLS and IMAP
implicit TLS when both modes are advertised. To use different listeners, set
`ORCHEO_STALWART_ENDPOINTS` on the API and worker hosts and enroll a new
connection. See the [endpoint guide](stalwart.md#configure-nonstandard-endpoints)
for defaults and private host settings.

Managed mail schedules are private to their creator. Use the signed
`cancel_scheduled_email` operation to cancel a pending schedule or queued
send. Generic run cancellation cannot cancel managed sends. A workspace pause
waits for admitted direct mailbox writes to settle. See the
[direct mail guide](stalwart.md#schedule-a-send) for cancellation and
reconciliation.

## Workspace-managed local connection secrets

Configure a dedicated operator-managed ORCHEO_CREDENTIAL_KEY on the API and
worker, using the same key as remote sign-ins when those are enabled. Keep
the key separate from the payload key and back it up securely. Restart the
services after configuration changes.

On the Workspace page, administrators can create, rotate and remove a
local connection secret. Removal is permanent and frees the name for reuse.
Existing bindings to the removed ID fail until rebound to a replacement.
Values are never returned. On Connections, open the
credentialed local connection's details to inspect its binding. A
**Needs secrets** badge shows how many required bindings are active.
Choose
**Bind secrets**, select an active workspace secret beside each required
variable, and review the impact before applying. All changed selections are
applied together. Administrators can also use `secretId` in the connection configuration.
The reviewed server profile's
`credentialEnv` names the environment variable supplied to the subprocess.
Do not place values in connection files or profiles.

For existing connections with `credentialRef`, the managed upgrade may stop
after starting the API with `WORKSPACE_SECRET_MIGRATION_REQUIRED`. Execution
remains paused and the worker and Beat are stopped. Keep the new API running
and sign in to its console as an administrator. Create the secret by entering
the credential from your approved secret management process, then use
**Bind secrets** on the connection to replace the legacy reference. Do not
resume execution in the console during the managed upgrade.
Do not copy environment files into the database. Review the connection dry
run and accept its impact, refresh affected workflow policy pins, review and
publish revisions, then run the runtime check before resuming execution.
In the workflow publish form choose **Take each connection's current policy**
under **Tool versions and policies**, check the plan and publish the
replacement. Re-point any triggers using the old revision to the
replacement and review its write approval. The runtime check lists historical
revisions with obsolete policy versions as `superseded`; they remain unable to
run. A stale workflow head remains blocked until you publish its replacement.
The upgrade prints these historical revision IDs and a reminder to re-point
their triggers. Review and re-point them before resuming unattended work.
Repeat for each credentialed local connection, including inference.
For a managed upgrade, run the trusted bootstrap's `upgrade --resume` command
shown above after the bindings and any required revision repairs, or use
`sudo orcheo-deploy upgrade --resume` if the installed helper supports it.
It runs the runtime and doctor
checks before resuming execution and starting the worker and Beat. If it
fails, correct the reported issue and repeat the same command. Check `status`
and `doctor` afterward. If the API is unavailable, inspect the service status
and journal before attempting manual recovery; do not delete the upgrade
journal or switch releases while the upgrade is in progress.

If an older helper already switched the release and failed, it has no upgrade
journal or `--resume` command. Confirm the new API is running, the migration
completed, execution is paused, and the worker and Beat are stopped. Bind the
secrets as above. Using the service account and workspace configuration as in
[Installation](#installation), run `orcheo runtime check --json` and
`orcheo doctor --json`. Resolve all failures before running
`orcheo workspace resume --json`, then start the worker and Beat with
`systemctl start orcheo-worker@default orcheo-beat@default`. Check status and
doctor afterward. Retain the pre-upgrade backup and previous release. For a
new upgrade, use the reviewed bootstrap or helper that supports `--resume`;
the installed helper snapshot does not update itself.
Rotation in the console preserves the binding and policy version. Revocation
blocks new launches and calls. The worker replaces a cached process before
its next call after rotation. Replace a removed binding with a new secret to
recover. Doctor checks each profile and its connection binding separately.

If the credential key is missing or mismatched, restore the original
ORCHEO_CREDENTIAL_KEY from its secure backup and restart the API and worker.
If the key is lost, configure a new credential key on the API and worker and
restart them. Revoke affected remote access at the provider and reconnect
the remote connections. For affected workspace secrets, remove the old secrets,
create replacements from the approved credential source, and bind them to their
local connections. Review affected policy pins and publish replacements as
described above before resuming execution. Doctor lists remote connection IDs
and workspace secret IDs separately.
