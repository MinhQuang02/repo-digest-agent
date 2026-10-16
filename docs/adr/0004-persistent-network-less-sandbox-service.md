# ADR 0004: Persistent network-less sandbox service

- Status: Accepted
- Date: 2026-10-15

## Context

Agent tools (`search_code`, `list_dir`, `read_file`, `find_symbol`) run ripgrep
and a symbol indexer over untrusted repository snapshots. The brief asked for one
Docker container per agent run with no network. The worker itself runs in a
container, and starting containers from there normally means mounting
`/var/run/docker.sock`, which is equivalent to root on the host.

None of the tools executes repository code: they only read and parse files.

| Option | Security | Complexity |
|---|---|---|
| a. Mount `docker.sock` in the worker | Poor: compromising the worker gives root on the host | Low |
| b. Rootless Docker on the VM | Good | High: user, subuid and service changes on the VM |
| c. `sandbox-runner` service that owns `docker.sock` and exposes a narrow API creating fixed-configuration containers | Fair: the runner is small and auditable but still root-equivalent | Medium |
| d. Long-running sandbox service with no network, reached over a Unix socket | Good: no `docker.sock` anywhere, no credentials, no network | Low |

## Decision

Option d. Compose runs a `sandbox` service:

- `network_mode: none`, non-root UID, `read_only: true`, `cap_drop: [ALL]`,
  `security_opt: [no-new-privileges:true]`, PID, memory and CPU limits, a small
  `tmpfs` for `/tmp`;
- the workspaces directory mounted **read-only**, plus a directory holding only
  the Unix socket;
- a small JSON protocol over the socket with a fixed set of operations. Every
  path argument is resolved inside `/workspaces/<run_id>/`, and every call has a
  timeout, an output size cap and `prlimit` CPU/memory limits.

The worker creates a run's workspace (`git archive`) before the run and deletes
it afterwards.

## Consequences

- No component mounts the Docker socket, and the VM needs no extra privileges or
  rootless setup.
- There is no fresh container per run. Isolation between concurrent runs relies
  on path confinement, read-only mounts and per-call limits. A crashing tool
  process can disturb other calls in flight; the service restarts automatically
  (`restart: unless-stopped`) and the worker retries the call.
- If tools ever need to execute repository code (builds, tests), revisit with
  option c.
- Implementation notes (P3): the service runs from the app image; the socket lives
  on a named volume shared with the worker; `prlimit` sets CPU time and address
  space but not the process count, because `RLIMIT_NPROC` counts every process of
  the uid, the worker's included (the container's `pids_limit` bounds it instead);
  workspaces have their symbolic links replaced by text files before any tool
  reads them.

## Alternatives considered

Options a–c above. Option a was rejected outright. Option b costs operator
changes on the VM for little gain over d. Option c remains the upgrade path.
