## ADDED Requirements

### Requirement: Directory fsync skips Windows directory handles and handler store checks effective write access

Worker directory-fsync operations SHALL use a shared helper that is a no-op when `os.name == 'nt'` (NTFS journals the atomic rename) and on POSIX opens the directory read-only, fsyncs it, and closes it. POSIX directory-fsync errors SHALL propagate and never be silently swallowed. `HandlerPackageStore` startup SHALL additionally verify effective directory read/write access and fail with a named error naming the path when the worker account cannot write.

#### Scenario: Handler pointer commit on Windows never opens a directory handle
- **WHEN** `HandlerPackageStore.commit_pointer` runs with `os.name == 'nt'` where `os.open` on directories raises `PermissionError`
- **THEN** the pointer file is atomically replaced without any directory `os.open` call and commit returns normally

#### Scenario: SYSTEM-only ACL on handler-releases is refused at startup by name
- **WHEN** `handler-releases` has a private DACL containing only SYSTEM/Administrators and the service account cannot create files in it
- **THEN** `HandlerPackageStore` startup raises `handler_registry_directory_not_writable_by_service_account` naming that path

### Requirement: Windows self-update co-switches installed compilation verifier with ordered two-service lifecycle

On Windows, when `verifier_service_name` (default `LivestackCompilationVerifier`; `null`/`""` disables) names an installed service, self-update SHALL update BOTH services' registry `Environment` `PYTHONPATH` (never touching verifier JSON config), restart stop worker -> stop verifier -> start verifier -> start worker, and verify BOTH RUNNING on target PYTHONPATH. Rollback SHALL restore both envs and worker config and repeat the order. Staging dirs SHALL be direct children of `releases_dir`.

#### Scenario: Verifier fails health on new release triggers dual rollback in order
- **WHEN** after a Windows switch the worker service is healthy but the verifier service is not RUNNING on the target PYTHONPATH
- **THEN** health verification times out, rollback restores BOTH services' previous registry `PYTHONPATH` values and worker config backup, restarts stop worker -> stop verifier -> start verifier -> start worker, and verifies both RUNNING on the previous PYTHONPATH

#### Scenario: Verifier not installed or disabled leaves only worker restarted
- **WHEN** `verifier_service_name` is `null`/`""` or its service is not installed (query exit 1060)
- **THEN** self-update switches and restarts only the worker service and never stops, starts or rewrites verifier entries
