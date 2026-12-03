# AGENTS.md

Instructions for **AI coding agents** working in the [OCI Python Framework](README.md) repository. Follow this file so new scripts stay consistent, safe, and maintainable.

Human-oriented setup and auth are in **`README.md`**.

## What this repository is

- A **thin template** for OCI automation with the [OCI Python SDK](https://github.com/oracle/oci-python-sdk).
- Shared boilerplate lives in **`ocimodules/functions.py`** (auth, CLI, compartments, regions, logging, `get_owner()`).
- **`application.py`** is the minimal starter script users copy for one-off tools.
- **`examples/<service>/`** holds **complete, runnable** scripts that scan tenancies (often all subscribed regions). Use them as the primary reference when adding similar scripts.

Prefer extending this repo’s patterns over inventing new frameworks.

## Golden rules

1. **Do not put script-specific logic in `ocimodules/functions.py`.** Only add helpers there if they are generic and reusable across many OCI scripts. Otherwise keep logic in the script under `examples/` or a new top-level script.
2. **Never commit credentials.** No API keys, `config`, `.pem`, session tokens, or real tenancy OCIDs in code or docs. Output files (`*.csv`, `*.xlsx`, `*.log`) are gitignored—do not force-add them.
3. **Preserve the standard CLI** for every script that uses `input_command_line()`: `-cp`, `-ip`, `-dt`, `-st`, `-i` / `--interactive`, `-rg`, `-c`, `-log`, `-h` / `--help`. Enable `-csv` / `-excel` via `input_command_line(export_options=True)` and `resolve_export_paths(cmd, csv_default, xlsx_default)` so they appear in help.
   Include `-cp all` when the report is useful across profiles/tenancies; follow
   **Multi-profile reports** below for combined output.
4. **Run scripts from the repository root** so imports and paths work:
   ```bash
   python examples/compute/list_imds_v1_instances.py
   ```
5. **Match existing style:** same auth/bootstrap block, `NoCircuitBreakerStrategy`, version check, optional `MyWriter`, compartment subtree filter for `-c`, and clear module docstring with usage examples.
6. **Minimize diff scope.** One focused script or helper per task; do not refactor unrelated examples unless the user asks.
7. **Commit and push only when the user explicitly asks.**
8. **Prefer OCI Resource Search over service list commands for discovery.** Use
   paginated regional searches for supported resources, then get APIs for needed
   details. Keep service lists where authoritative relationships, freshness, or
   unsupported resources require them; document why.

## Where to add code

| Goal | Location |
| --- | --- |
| New inventory / audit / report script | `examples/<area>/<descriptive_name>.py` (e.g. `examples/database/...`) |
| Quick single-region prototype | Copy `application.py` to a new file at repo root **or** add under `examples/` if it should be kept |
| Shared auth, compartments, owner tags | `ocimodules/functions.py` (generic only) |
| User-facing documentation | `README.md` (avoid duplicating long API lists—link to OCI docs when needed) |
| Agent-oriented conventions | This file (`AGENTS.md`) |

## Bootstrap pattern (required for `examples/` scripts)

Examples are not installed as a package. Insert the repo root on `sys.path` before importing `ocimodules`:

```python
import os
import sys

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from ocimodules.functions import (
    login,
    input_command_line,
    create_signer,
    check_oci_version,
    # ... other helpers as needed
)

import oci
oci.circuit_breaker.GLOBAL_CIRCUIT_BREAKER_STRATEGY = oci.circuit_breaker.NoCircuitBreakerStrategy()
```

Set `MIN_OCI_VERSION = "2.88.0"` (or align with `requirements.txt`) and a `SCRIPT_VERSION` date string; call `check_oci_version(MIN_OCI_VERSION)` at the start of `main()`.

## Standard `main()` flow

1. Parse CLI (see next section).
2. Optional logging: `MyWriter(sys.stdout, cmd.log_file)` and restore stdout in a `finally` block.
3. `config, signer = create_signer(...)` with the same arguments as existing examples (`interactive=(cmd.interactive_profile != "")`, `region=cmd.region`).
4. `login(config, signer)`; print tenant via `GetTenantName`.
5. Regions: `SubscribedRegions`; if `cmd.region` is set, validate it is subscribed and scan **only** that region; else scan **all** subscribed regions (sorted).
6. Compartments: `GetFullCompartments`; if `cmd.compartment`, `FindCompartment` and filter to that subtree (copy `_instance_in_compartment_subtree` / `compartments_to_scan` from an example—do not reimplement differently).
7. Create **regional** SDK clients with `regional_config = dict(config); regional_config["region"] = region`.
8. Discover candidates through Resource Search where supported, then enrich only
   the resources needed for the report. Handle `403`/`404` without aborting the
   whole scan where appropriate, and report gaps that affect completeness.
9. For multi-profile support, submit structured results before printing tables or
   writing exports. Otherwise print the normal summary and export paths.

For a **single-region** script tied to `config["region"]` only, `application.py` is enough; for tenancy-wide reports, follow the **multi-region + ThreadPoolExecutor (one worker per region)** pattern in `examples/blockvolume/list_unattached_volumes.py` and siblings.

## Script-specific CLI flags

Register optional flags on the shared parser so `-h` / `--help` lists them:

| Need | Call |
| --- | --- |
| CSV / Excel export | `input_command_line(export_options=True)` then `resolve_export_paths(cmd, "default.csv", "default.xlsx")` |
| Multiple profiles / tenancies | `multi_profile_option=True` plus `submit_profile_report()` before normal output |
| Minimum age filter | `min_age_option=True` (sets `cmd.min_age_days`) |
| IMDS `-disable` | `disable_imds_v1_option=True` (sets `cmd.disable_imds_v1`) |
| VCN selector `-vcn` | `vcn_option=True` (sets `cmd.vcn`, OCID or display name) |

Only add new flags to `functions.py` when multiple scripts share them; otherwise extend `input_command_line()` with a new optional `*_option` parameter.

## Multi-profile reports

- Enable `input_command_line(multi_profile_option=True)` for read-only inventory,
  audit, and report scripts when scanning several profiles/tenancies is useful.
  Include a runnable `-cp all` example in the module docstring. Keep mutating or
  interactive provisioning tools single-profile unless explicitly requested;
  the shared parser rejects `-cp all -disable` for IMDS updates.
- Reuse the framework runner. It executes once per unique **tenancy + user**,
  preserves different users in the same tenancy, and selects API/session auth
  per profile. Session identity comes from the token subject. Do not write a
  separate profile loop or deduplicate by tenancy alone.
- `-cp all` must produce **one combined listing**, with a **Tenancy name** column
  on every row. Combine CSV/Excel exports into the requested filenames and use
  one log. Reports with multiple sections keep those sections combined across
  profiles. Do not print or export separate per-profile listings.
- Before normal table printing or export, call
  `submit_profile_report(cmd, tenant_name, tables, errors=errors)` and return from
  `main()` when it returns True. Each table contains `title`, `export_columns`,
  and typed `rows`; optional keys are `display_keys`, `int_columns`,
  `float_columns`, and `csv_suffix` for reports with several CSV sections.
  Keep `resolve_export_paths()` for default filenames. Ensure new visible
  columns appear in both the normal table and the combined table schema.
- Region, compartment, and script-specific filters apply separately to each
  profile. Include partial-scan warnings in the submitted report. The runner
  continues after a profile failure and returns a nonzero batch status for
  failures or reported gaps. Preserve normal single-profile behavior.

## OCI API patterns agents should know

- **Discovery:** prefer `search_region_resources()` / `search_resource_details()`
  for supported resource types, once per region with pagination and compartment
  filtering. Fetch service details by get API when indexed fields are insufficient
  or current state matters. Search is eventually consistent; surface search/get
  failures instead of silently falling back to service list scans. Keep service
  lists for authoritative relationships (attachments, IPs within a subnet),
  identity-domain SCIM users, Audit events, and resources not supported by Search.
- **Pagination:** use `oci.pagination.list_call_get_all_results(...)` for list APIs.
- **Compartment scope:** apply the selected subtree to Search results. Necessary
  service list calls often require a compartment OCID; verify their scope and
  supported filters rather than assuming `compartment_id_in_subtree` exists.
- **Regional endpoints:** Block Storage, Compute, Load Balancer, Object Storage, etc. need a client per region.
- **Object Storage namespace:** resolve once per tenancy with `get_namespace()` (home region client is typical).
- **Throttling (HTTP 429):** long scans in examples use retry strategies and sometimes per-region throttle flags; copy that pattern when adding heavy list/get loops rather than unbounded parallel calls in one region.
- **Service errors:** catch `oci.exceptions.ServiceError`; treat missing IAM in a compartment as skip, not fatal, unless the script’s purpose requires hard failure.

Verify parameter names against the installed SDK or [OCI API docs](https://docs.oracle.com/en-us/iaas/api/)—do not guess.

## Inventory correctness and performance lessons

- **Discover once, enrich selectively.** Query each resource type once per region
  with pagination, then reuse the results. Skip detail/attachment work in empty
  regions. In compute reports, skip attachment queries for compartments without
  discovered report instances and fetch volume details only for those instances.
  Apply reliable filters early, while preserving candidates with unknown indexed
  values for live verification.
- **Filter attached volumes before getting details.** For unattached-volume
  reports, collect live attachment IDs and exclude them from Search candidates
  before calling `get_volume` / `get_boot_volume`. Search alone does not establish
  that a volume is unattached.
- **Volumes and instances can be in different compartments.** Attachments are
  scoped to the instance's compartment. Fetch the volume itself by OCID, even
  when it is outside `-c`. An unattached-volume scan must check all accessible
  instance compartments, including those outside the selected volume subtree;
  do not omit them based only on indexed instance results. Report unreadable
  attachment scopes as gaps instead of claiming complete attachment coverage.
- **A boot volume can be a data disk.** A data-volume attachment can contain an
  `ocid1.bootvolume...` identifier. Use `get_boot_volume` for that identifier,
  rather than assuming every data attachment uses `get_volume`. Exclude the
  union of boot and data attachment IDs when finding unattached volumes.
- **Bound concurrency and preserve partial results.** Use a small worker limit
  inside a region (the volume example uses four), clients local to each worker,
  and the existing 429/backoff strategy. Keep successful attachment results when
  another list call fails. Restrict boot attachment queries to relevant ADs only
  when AD information is complete; otherwise scan all ADs.
- **Identity Domains and legacy IAM are different sources.** Read domain users
  through SCIM, explicitly requesting `active` and the user-state last-login
  attribute. Query legacy `GetUser` only for OCIDs not already collected from a
  domain (`search_resource_details(..., exclude_ids=...)`). A valid domain user
  can return 404 from legacy `GetUser`. Deduplicate by OCID, not user name;
  different domains may contain the same name. Missing login history is unknown,
  and missing status must not be presented as inactive.
- **Diagnose errors before inferring absence or missing IAM.** A 404
  `NotAuthorizedOrNotFound` does not distinguish those causes; also check endpoint
  selection, resource type, region, and profile identity. A working profile in
  one region does not establish that authentication works in every region.
  Use targeted read-only checks and retain useful error context without printing
  credentials or tokens.

## Owner / mandatory tags

Scripts that show an **Owner** column should use:

```python
from ocimodules.functions import get_owner

info = get_owner(resource.defined_tags, config=config, config_profile=cmd.config_profile)
owner = info.get("owner") or "-"
```

Tag namespace and keys come from the user’s **`~/.oci/config`** profile (`owner_namespace`, `owner_name`, `owner_created`). Values in README are **examples**; they must match the tenancy’s defined-tag setup. Do not hardcode tag namespaces in script logic.

## Exports and optional dependencies

- **CSV:** standard library `csv`; default filenames like `report.csv`; use `_ensure_export_extension` pattern from block volume example.
- **Excel:** use `write_excel_export_file()` from `functions.py` with `int_columns` / `float_columns` so numeric fields are real Excel numbers, not text.
- Exports are gitignored—generate them at runtime only.

## Reference examples (copy patterns from here)

| Script | Patterns to reuse |
| --- | --- |
| `examples/blockvolume/list_unattached_volumes.py` | Search candidates before detail gets, bounded attachment workers across all compartments, boot-as-data exclusion, 429 retry, exports and age filter |
| `examples/compute/list_imds_v1_instances.py` | Resource Search discovery + live instance get, mutating action flag (`-disable`) with throttle-aware updates |
| `examples/compute/list_windows_license_included.py` | Lighter scan, instance licensing fields |
| `examples/compute/list_compute_instances.py` | Full instance inventory, images, attachments, boot/block totals, CSV/Excel |
| `examples/objectstorage/list_public_buckets.py` | `get_namespace`, Search discovery + live `get_bucket` details |
| `examples/networking/list_load_balancer_tls_ciphers.py` | Listener-level reporting, SDK doc-derived predefined cipher maps |
| `examples/networking/list_vcn_ip_addresses.py` | Single-resource lookup by OCID or name (`-vcn`), cross-compartment child resources, private/public/IPv6 IPs per subnet |
| `examples/IAM/list_user_api_keys.py` | Tenancy-scoped Identity: users and API key fingerprints with `time_created` |
| `examples/IAM/list_lasts_logins.py` | SCIM user status and last login, legacy fallback excluding known domain OCIDs, combined `-cp all` report |
| `examples/audit/list_post_audit_events.py` | Regional Audit ListEvents, filter POST in a time window, CSV/Excel |
| `examples/ocvs/addESXihosts.py` | Interactive add ESXi hosts: Resource Search SDDC discovery, guided CreateEsxiHost |

When adding a script in a new folder under `examples/`, mirror docstring **Usage** lines and the same header/summary output style.

## Testing and verification

- Run `python -m py_compile path/to/script.py` after edits.
- If the environment has valid `~/.oci/config`, a dry run with `-rg <one region> -c <small compartment>` is ideal; never ask to commit config or keys.
- Do not claim a script works without running at least syntax compile (or a real run when credentials exist).

## IAM and security notes for generated scripts

- Document **minimum IAM** in the script docstring (e.g. read-only inspect/list/get for the relevant service).
- Avoid writing secrets to logs; `-log` captures printed output including resource names and OCIDs.
- Prefer read-only operations unless the user explicitly requests create/update/delete.

## Checklist for a new example script

- [ ] Path under `examples/<area>/` with clear name (`list_`, `report_`, etc.)
- [ ] Module docstring with purpose and example commands from repo root
- [ ] `_REPO_ROOT` + `ocimodules` import + circuit breaker disable
- [ ] Framework CLI preserved; custom flags via `parse_cmd` if needed
- [ ] OCI Search preferred for supported discovery; necessary service list calls justified
- [ ] `-cp all` enabled where useful, with combined Tenancy name column and structured report submission
- [ ] `-c` compartment subtree filter when scanning many compartments
- [ ] Multi-region behavior consistent with other examples when the resource is regional
- [ ] `403`/`404` handled gracefully where appropriate
- [ ] No secrets, no unrelated refactors, no script-specific code in `functions.py`
- [ ] Update `README.md` only if the user wants user-facing docs changed (optional one-line mention in Features is enough when asked)

## Repository remote

Published copy: **https://github.com/RichardORCL/OCI-ScriptFrameWork** (`main`). Push only on user request.
