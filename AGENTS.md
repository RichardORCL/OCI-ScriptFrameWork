# AGENTS.md

Instructions for **AI coding agents** working in the [OCI Python Framework](README.md) repository. Follow this file so new scripts stay consistent, safe, and maintainable. Human-oriented setup, auth and the function reference are in **`README.md`**.

## What this repository is

- A **thin template** for OCI automation with the [OCI Python SDK](https://github.com/oracle/oci-python-sdk).
- Shared boilerplate lives in **`ocimodules/functions.py`** (auth, CLI, `-cp all` runner, compartments, regions, Resource Search, exports, logging, `get_owner()`).
- **`application.py`** is the minimal starter script users copy for one-off tools.
- **`examples/<area>/`** holds **complete, runnable** scripts that scan tenancies (usually all subscribed regions). Use them as the primary reference when adding similar scripts.

Prefer extending this repo's patterns over inventing new frameworks.

## Golden rules

1. **Keep `ocimodules/functions.py` generic.** Only add helpers that many OCI scripts can reuse; keep script-specific logic in the script.
2. **Never commit credentials.** No API keys, `config`, `.pem`, session tokens, or real tenancy OCIDs in code or docs. Output files (`*.csv`, `*.xlsx`, `*.log`) are gitignored; do not force-add them.
3. **Preserve the standard CLI** from `input_command_line()`: `-cp`, `-ip`, `-dt`, `-st`, `-i` / `--interactive`, `-rg`, `-c`, `-log`, `-h`. Enable `-cp all` for read-only reports (see **Multi-profile reports**).
4. **Run scripts from the repository root**, e.g. `python examples/compute/list_imds_v1_instances.py`.
5. **Match existing style:** same bootstrap block, version constants and banner, `MyWriter`, `-c` subtree filter, and a module docstring (see **Script conventions**).
6. **Prefer OCI Resource Search for discovery**, then get APIs for live details. Keep service list calls only where Search cannot answer (relationships, freshness, unsupported types) and say why in a comment.
7. **Minimize diff scope.** One focused script or helper per task; do not refactor unrelated examples unless the user asks.
8. **Commit and push only when the user explicitly asks.**

## Where to add code

| Goal | Location |
| --- | --- |
| New inventory / audit / report script | `examples/<area>/<verb>_<noun>.py` (e.g. `examples/database/list_autonomous_backups.py`) |
| Quick single-region prototype | Copy `application.py` to a new file at repo root, or under `examples/` if it should be kept |
| Shared auth, compartments, CLI options, owner tags | `ocimodules/functions.py` (generic only) |
| User-facing documentation | `README.md` (add new examples to its **Examples** table) |
| Agent-oriented conventions | This file |

## Script conventions

- **File name:** lowercase snake_case starting with a verb: `list_` (reports), `summarize_` (aggregates), `add_` / `update_` (changes resources).
- **Bootstrap** (examples are not an installed package):

  ```python
  _REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
  if _REPO_ROOT not in sys.path:
      sys.path.insert(0, _REPO_ROOT)

  from ocimodules.functions import (login, input_command_line, create_signer, check_oci_version, ...)

  oci.circuit_breaker.GLOBAL_CIRCUIT_BREAKER_STRATEGY = oci.circuit_breaker.NoCircuitBreakerStrategy()
  ```

- **Versions:** `MIN_OCI_VERSION = "2.88.0"` (higher only when a newer SDK API is needed; say so in the README Examples table) and `SCRIPT_VERSION = "YY.MM.DD"`. Call `check_oci_version(MIN_OCI_VERSION)` first in `main()` and print `Script: <file>.py  Version: <SCRIPT_VERSION>`.
- **Docstring:** one-line purpose; short notes on scope and data sources; a minimum **IAM** line; `Usage (from repository root):` with `python examples/...` lines (plain run first, then `-cp all`, then other options); `Excel export requires: pip install openpyxl` when `-excel` is supported.

## Standard `main()` flow

1. `check_oci_version(MIN_OCI_VERSION)`, then `cmd = parse_cmd()` / `input_command_line(...)`.
2. Optional logging: `sys.stdout = MyWriter(sys.stdout, cmd.log_file)`, restored in a `finally` block.
3. `config, signer = create_signer(cmd.config_profile, cmd.is_instance_principals, cmd.is_delegation_token, cmd.is_security_token, interactive=(cmd.interactive_profile != ""), region=cmd.region)`.
4. `login(config, signer)`; print the tenancy via `GetTenantName`.
5. Regions: `SubscribedRegions`; with `-rg`, check it is subscribed and scan **only** that region; otherwise scan **all** subscribed regions (sorted).
6. Compartments: `GetFullCompartments`; with `-c`, `FindCompartment` and limit to `compartments_to_scan(compartments, selected_id)` (from `functions.py`; do not reimplement).
7. Create **regional** clients: `regional_config = dict(config); regional_config["region"] = region`. For tenancy-wide reports use one `ThreadPoolExecutor` worker per region (see `list_unattached_volumes.py`).
8. Discover with `search_region_resources()` / `search_resource_details()`, then enrich only what the report needs. Handle `403`/`404` without aborting the whole scan, and report gaps that affect completeness.
9. Call `submit_profile_report()` (returns True in a `-cp all` child: return from `main()`), then print the table, totals and export paths.

## CLI options

| Need | Call |
| --- | --- |
| CSV / Excel export | `input_command_line(export_options=True)` then `resolve_export_paths(cmd, "default.csv", "default.xlsx")` |
| Multiple profiles | `multi_profile_option=True` plus `submit_profile_report()` |
| Minimum age filter | `min_age_option=True` (`cmd.min_age_days`) |
| IMDS `-disable` | `disable_imds_v1_option=True` (`cmd.disable_imds_v1`) |
| VCN selector `-vcn` | `vcn_option=True` (`cmd.vcn`, OCID or display name) |
| Option used by one script only | `extra_arguments=callback`, where `callback(parser)` calls `parser.add_argument(...)` (see `-hours` in `list_post_audit_events.py`) |

Add a new `*_option` parameter to `input_command_line()` only when several scripts share the option. Never strip arguments from `sys.argv` by hand: options must appear in `-h`.

## Multi-profile reports

- Use `input_command_line(multi_profile_option=True)` for read-only inventory, audit and report scripts. Keep scripts that change resources or prompt the user single-profile (the parser already rejects `-cp all -disable`).
- The framework runner runs one child process per unique **tenancy + user** with the right auth per profile. Do not write your own profile loop or deduplicate by tenancy alone.
- `-cp all` produces **one combined listing** with a **Tenancy name** column, combined CSV/Excel files and one log. Never print or export per-profile listings.
- Before printing or exporting, call `submit_profile_report(cmd, tenant_name, tables, errors=errors)` and return when it returns True. Each table has `title`, `export_columns` and typed `rows`; optional `display_keys`, `int_columns`, `float_columns`, and `csv_suffix` (for several CSV sections). Keep the table schema in sync with the normal printed columns.
- Include partial-scan warnings in `errors`; the runner exits nonzero for failed profiles or reported gaps.

## OCI API patterns

- **Discovery:** Search once per region with pagination and compartment filtering; use get APIs when indexed fields are insufficient or current state matters. Search is eventually consistent; surface search/get failures instead of silently falling back to list scans. Service lists remain for relationships (attachments, IPs in a subnet), identity-domain users (SCIM), Audit events and types Search does not support.
- **Pagination:** `oci.pagination.list_call_get_all_results(...)` for list APIs.
- **Compartment scope:** apply the `-c` subtree to Search results. Many list APIs need a compartment OCID; check the SDK before assuming `compartment_id_in_subtree` exists.
- **Regional endpoints:** Compute, Block Storage, Load Balancer, Object Storage, Audit etc. need a client per region. Identity is tenancy-wide: use the home region.
- **Object Storage namespace:** resolve once per tenancy with `get_namespace()`.
- **Throttling (HTTP 429):** reuse the retry strategies and small per-region worker limits from the examples; no unbounded parallel calls in one region.
- **Errors:** catch `oci.exceptions.ServiceError`. A 404 `NotAuthorizedOrNotFound` can mean missing IAM, wrong region/endpoint, or a missing resource; report it as a gap rather than guessing.

Verify parameter names against the installed SDK or the [OCI API docs](https://docs.oracle.com/en-us/iaas/api/); do not guess.

## Lessons from existing examples

- **Discover once, enrich selectively.** Skip detail and attachment work in empty regions or compartments; apply reliable filters before get calls, but keep candidates whose indexed values are unknown for live checks.
- **Volume attachments live in the instance's compartment**, which can differ from the volume's. An unattached-volume scan must read attachments in all accessible compartments (also outside `-c`), exclude attached IDs before calling `get_volume` / `get_boot_volume`, and treat a boot volume attached as a data disk (`ocid1.bootvolume...` in a volume attachment) as attached.
- **Bound concurrency, keep partial results.** Small worker pools per region (the volume example uses four), clients per worker, and keep successful results when another call fails.
- **Identity Domains vs legacy IAM.** Read domain users via SCIM (request `active` and the last-login attribute); query legacy `GetUser` only for OCIDs not already seen (`exclude_ids=`). Deduplicate by OCID, not name. Missing login data is unknown, not inactive.

## Owner / mandatory tags

Scripts with an **Owner** column use:

```python
info = get_owner(resource.defined_tags, config=config, config_profile=cmd.config_profile)
owner = info.get("owner") or "-"
```

Tag namespace and keys come from the supplied config or selected OCI profile
(`owner_namespace`, `owner_name`, `owner_created`). Cloud Shell and principal
authentication can use environment fallbacks: `OCI_OWNER_NAMESPACE`,
`OCI_OWNER_NAME`, `OCI_OWNER_CREATED`. Complete profile mappings take precedence;
each source must provide all three values. Keep using `get_owner()` rather than
adding script-specific tag lookup or editing Cloud Shell's managed auth config.
Do not hardcode tag namespaces.

## Exports

- **CSV:** standard library `csv`; `resolve_export_paths()` applies default names and adds missing extensions.
- **Excel:** `write_excel_export_file()` / `write_excel_export_sheets()` with `int_columns` / `float_columns` so numbers are real Excel numbers.

## Reference examples

| Script | Patterns to reuse |
| --- | --- |
| `examples/blockvolume/list_unattached_volumes.py` | Search candidates before detail gets, bounded attachment workers across all compartments, boot-as-data exclusion, 429 retry, exports, `-minage` |
| `examples/compute/list_compute_instances.py` | Full instance inventory, images, attachments, boot/block totals, CSV/Excel |
| `examples/compute/list_imds_v1_instances.py` | Search + live instance get, mutating flag (`-disable`) with throttle-aware updates |
| `examples/compute/list_windows_license_included.py` | Lighter scan, instance licensing fields |
| `examples/compute/summarize_compute.py` | One Search per region, aggregated totals, `PARTIAL` marking |
| `examples/objectstorage/list_public_buckets.py` | `get_namespace`, Search + live `get_bucket` |
| `examples/networking/list_all_vcn.py` | Search-only report from indexed fields |
| `examples/networking/list_load_balancer_tls_ciphers.py` | Listener-level rows, SDK-derived predefined cipher maps |
| `examples/networking/list_vcn_ip_addresses.py` | Lookup by OCID or name (`-vcn`), cross-compartment child resources, two report sections |
| `examples/IAM/list_user_api_keys.py` | Tenancy-scoped Identity: users and API key fingerprints |
| `examples/IAM/list_last_logins.py` | SCIM user status and last login, legacy IAM with `exclude_ids` |
| `examples/audit/list_post_audit_events.py` | Regional Audit ListEvents, time window, script-only option via `extra_arguments` |
| `examples/ocvs/list_esxi_host_billing.py` | Search + get plus an authoritative list call, two sections (`csv_suffix`, multi-sheet Excel) |
| `examples/ocvs/add_esxi_hosts.py` | Interactive single-profile workflow that creates resources after confirmation |

## Testing and verification

- Run `python -m py_compile path/to/script.py` after edits, and `python -m unittest tests/test_*.py` when a local `tests/` folder exists.
- With valid credentials, a dry run with `-rg <one region> -c <small compartment>` is ideal; never ask to commit config or keys.
- Do not claim a script works without at least a syntax check (or a real run when credentials exist).

## Security

- Document **minimum IAM** in the docstring; prefer read-only operations unless the user asks for create/update/delete.
- Never print or log secrets; `-log` captures everything printed, including resource names and OCIDs.

## Checklist for a new example script

- [ ] `examples/<area>/<verb>_<noun>.py`, snake_case
- [ ] Docstring: purpose, IAM line, `Usage (from repository root)` with `python` commands
- [ ] Bootstrap, `MIN_OCI_VERSION` / `SCRIPT_VERSION`, version banner, circuit breaker disabled
- [ ] Standard CLI preserved; extra options via `*_option` or `extra_arguments`
- [ ] Resource Search for discovery; any service list call justified
- [ ] `-c` via `compartments_to_scan()`; `-rg` / all subscribed regions
- [ ] `-cp all` with `submit_profile_report()` for read-only reports
- [ ] `403`/`404` handled and reported as gaps
- [ ] README **Examples** table updated
- [ ] No secrets, no unrelated refactors, no script-specific code in `functions.py`

## Repository remote

Published copy: **https://github.com/RichardORCL/OCI-ScriptFrameWork** (`main`). Push only on user request.
