"""Report OCVS ESXi host billing commitments and unused billing donor terms.

Adapted from RichardORCL/OCVS-Billing/getbilling.py:
https://github.com/RichardORCL/OCVS-Billing/blob/main/getbilling.py

Search discovers ESXi hosts once per subscribed region, with pagination. Live
get_esxi_host calls supply billing fields; SDDC names are cached per region.
Search indexing can lag behind changes. Billing donors require the authoritative
list_esxi_hosts(is_billing_donors_only=True) API per compartment: these are deleted
hosts with billing terms remaining, so an empty Search result does not skip them.
A donor can also appear among indexed hosts; the two tables are separate views.

Defaults to DEFAULT and all subscribed regions. -rg selects one subscribed region;
-c selects a compartment subtree for both tables. -cp all combines unique tenancy
and user profiles, adding Tenancy name. No prompts or changes to OCVS resources.
CSV/Excel exports are opt-in: -csv report writes report_hosts.csv and
report_donors.csv; -excel report writes one workbook with two sheets.
Dates and calendar-day differences use UTC. Negative Days left means the reported
billing-cycle end date has passed. An empty next commitment means the current
commitment continues and is displayed as that commitment. Unknown values use '-'.

Minimum IAM: inspect compartments in tenancy; read sddcs in the scanned scope
(includes ESXi host list/get and SDDC get), plus access to tenancy metadata and
region subscriptions used by the framework. Failed lookups are reported as gaps.

Usage (from repository root):
    python3 examples/ocvs/getbilling.py
    python3 examples/ocvs/getbilling.py -cp MYPROFILE
    python3 examples/ocvs/getbilling.py -cp all
    python3 examples/ocvs/getbilling.py -rg eu-frankfurt-1 -c /root/prod
    python3 examples/ocvs/getbilling.py -csv report -excel report
    python3 examples/ocvs/getbilling.py -log ocvs_billing.txt

Excel export requires: pip install openpyxl
"""

import csv
import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from ocimodules.functions import (
    login, input_command_line, create_signer, check_oci_version, MyWriter,
    GetTenantName, SubscribedRegions, GetFullCompartments, FindCompartment,
    resolve_export_paths, submit_profile_report, write_excel_export_sheets,
)

import oci
from oci.retry import RetryStrategyBuilder

oci.circuit_breaker.GLOBAL_CIRCUIT_BREAKER_STRATEGY = oci.circuit_breaker.NoCircuitBreakerStrategy()

MIN_OCI_VERSION = "2.164.0"
SCRIPT_VERSION = "26.12.03"
DEFAULT_CSV_EXPORT = "ocvs_billing.csv"
DEFAULT_XLSX_EXPORT = "ocvs_billing.xlsx"
SEARCH_QUERY = "query vmwareesxihost resources"

HOST_COLUMNS = [
    ("region", "Region"), ("compartment_path", "Compartment"), ("name", "ESXi host"),
    ("sddc_name", "SDDC"), ("lifecycle_state", "Lifecycle state"), ("shape", "Host shape"),
    ("ocpus", "OCPUs"), ("created", "Created (UTC)"), ("age_days", "Days old"),
    ("current_commitment", "Current commitment"), ("contract_end", "Contract end (UTC)"),
    ("next_commitment", "Next commitment"), ("days_left", "Days left"),
    ("host_id", "Host OCID"), ("sddc_id", "SDDC OCID"),
]
DONOR_COLUMNS = [
    ("region", "Region"), ("compartment_path", "Compartment"), ("name", "ESXi host"),
    ("shape", "Host shape"), ("ocpus", "OCPUs"),
    ("current_commitment", "Current commitment"), ("contract_end", "Contract end (UTC)"),
    ("days_left", "Days left"), ("host_id", "Host OCID"),
]

THROTTLE_RETRY_STRATEGY = RetryStrategyBuilder(
    max_attempts_check=True, max_attempts=15, total_elapsed_time_check=False,
    retry_max_wait_between_calls=120, retry_base_sleep_time=5,
    backoff_type=oci.retry.BACKOFF_FULL_JITTER_EQUAL_ON_THROTTLE_VALUE,
).add_service_error_check(
    service_error_retry_config=oci.retry.retry_checkers.RETRYABLE_STATUSES_AND_CODES,
).get_retry_strategy()


def paginate(operation, **kwargs):
    return oci.pagination.list_call_get_all_results(
        operation, retry_strategy=THROTTLE_RETRY_STRATEGY, **kwargs).data


def _instance_in_compartment_subtree(instance_compartment_id, selected_compartment_id, compartments):
    if instance_compartment_id == selected_compartment_id:
        return True
    path_by_id = {c.details.id: c.fullpath for c in compartments}
    selected_path = path_by_id.get(selected_compartment_id)
    instance_path = path_by_id.get(instance_compartment_id)
    if not selected_path or not instance_path:
        return instance_compartment_id == selected_compartment_id
    return instance_path == selected_path or instance_path.startswith(selected_path + "/")


def compartments_to_scan(all_compartments, selected_compartment_id):
    if not selected_compartment_id:
        return all_compartments
    return [c for c in all_compartments if _instance_in_compartment_subtree(
        c.details.id, selected_compartment_id, all_compartments)]


def utc_date(value):
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).date()


def billing_row(host, region, paths, today):
    created = utc_date(host.time_created)
    end = utc_date(host.billing_contract_end_date)
    commitment = host.current_commitment or "-"
    return {
        "region": region,
        "compartment_path": paths[host.compartment_id],
        "name": host.display_name or host.id,
        "lifecycle_state": host.lifecycle_state or "-",
        "shape": host.host_shape_name or "-",
        "ocpus": host.host_ocpu_count if host.host_ocpu_count is not None else "-",
        "created": created.isoformat() if created else "-",
        "age_days": max(0, (today - created).days) if created else "-",
        "current_commitment": commitment,
        "contract_end": end.isoformat() if end else "-",
        "next_commitment": host.next_commitment or commitment,
        "days_left": (end - today).days if end else "-",
        "host_id": host.id,
        "sddc_id": host.sddc_id or "-",
    }


def region_from_ocid(identifier, fallback):
    parts = (identifier or "").split(".")
    return parts[3] if len(parts) > 3 and parts[3] else fallback


def service_error(label, error):
    return "{}: HTTP {} ({}) {}".format(label, error.status, error.code, error.message)


def scan_region(config, signer, region, compartments, today):
    """One worker per region; donor failures never suppress the host Search."""
    regional_config = dict(config)
    regional_config["region"] = region
    paths = {comp.details.id: comp.fullpath for comp in compartments}
    if not paths:
        return region, [], [], []
    esxi = oci.ocvp.EsxiHostClient(regional_config, signer=signer)
    search = oci.resource_search.ResourceSearchClient(regional_config, signer=signer)
    errors, host_rows, donor_rows = [], [], []
    sddc_cache, sddc_clients = {}, {}

    def sddc_name(identifier, compartment_path):
        if not identifier:
            return "-"
        if identifier in sddc_cache:
            return sddc_cache[identifier]
        # Cache failed resolutions too, so one inaccessible SDDC does not cause
        # a repeated get for every host. The OCID remains visible in exports.
        sddc_cache[identifier] = identifier
        sddc_region = region_from_ocid(identifier, region)
        if sddc_region not in sddc_clients:
            cfg = dict(config)
            cfg["region"] = sddc_region
            sddc_clients[sddc_region] = oci.ocvp.SddcClient(cfg, signer=signer)
        try:
            sddc = sddc_clients[sddc_region].get_sddc(
                identifier, retry_strategy=THROTTLE_RETRY_STRATEGY).data
            sddc_cache[identifier] = sddc.display_name or identifier
        except oci.exceptions.ServiceError as error:
            errors.append((compartment_path, service_error("SDDC " + identifier, error)))
        return sddc_cache[identifier]

    # Do not filter deleted Search hits before get: transitioning/deleted hosts
    # can still be relevant to billing, unlike normal infrastructure inventories.
    try:
        hits = paginate(search.search_resources, search_details=oci.resource_search.models.StructuredSearchDetails(
            type="Structured", query=SEARCH_QUERY, matching_context_type="NONE"), limit=1000)
    except oci.exceptions.ServiceError as error:
        errors.append(("/region", service_error("Search ESXi hosts", error)))
        hits = []
    seen_hosts = set()
    for hit in hits:
        if hit.compartment_id not in paths or not hit.identifier or hit.identifier in seen_hosts:
            continue
        seen_hosts.add(hit.identifier)
        try:
            host = esxi.get_esxi_host(hit.identifier, retry_strategy=THROTTLE_RETRY_STRATEGY).data
        except oci.exceptions.ServiceError as error:
            errors.append((paths[hit.compartment_id], service_error("ESXi host " + hit.identifier, error)))
            continue
        if host.compartment_id not in paths:
            continue
        row = billing_row(host, region, paths, today)
        row["sddc_name"] = sddc_name(host.sddc_id, row["compartment_path"])
        host_rows.append(row)

    # Donors must still be listed in compartments without any indexed/live hosts.
    seen_donors = set()
    for comp in compartments:
        try:
            donors = paginate(esxi.list_esxi_hosts, compartment_id=comp.details.id, is_billing_donors_only=True)
        except oci.exceptions.ServiceError as error:
            errors.append((comp.fullpath, service_error("List billing donors", error)))
            continue
        for donor in donors:
            if donor.compartment_id not in paths or not donor.id or donor.id in seen_donors:
                continue
            seen_donors.add(donor.id)
            donor_rows.append(billing_row(donor, region, paths, today))
    return region, host_rows, donor_rows, errors


def report_tables(host_rows, donor_rows):
    def table(title, columns, rows, suffix):
        return {
            "title": title, "export_columns": columns,
            "rows": sorted(rows, key=lambda row: (row["region"], row["compartment_path"], row["name"], row["host_id"])),
            "display_keys": [key for key, _ in columns if key not in ("host_id", "sddc_id")],
            "int_columns": ["age_days", "days_left"], "float_columns": ["ocpus"],
            "csv_suffix": suffix,
        }
    return [table("ESXi host billing", HOST_COLUMNS, host_rows, "_hosts"),
            table("Billing donors", DONOR_COLUMNS, donor_rows, "_donors")]


def print_table(table):
    columns = dict(table["export_columns"])
    keys = table["display_keys"]
    rows = [[str(row.get(key, "-")) for key in keys] for row in table["rows"]]
    widths = [max(len(columns[key]), max((len(row[i]) for row in rows), default=0)) for i, key in enumerate(keys)]
    fmt = "  ".join("{:<" + str(width) + "}" for width in widths)
    print("\n{}".format(table["title"]))
    print(fmt.format(*(columns[key] for key in keys)))
    print(fmt.format(*("-" * width for width in widths)))
    for row in rows:
        print(fmt.format(*row))
    print("Total rows: {}".format(len(rows)))


def write_csv_exports(path, tables):
    stem, extension = os.path.splitext(path)
    for table in tables:
        filename = stem + table["csv_suffix"] + extension
        columns = table["export_columns"]
        with open(filename, "w", newline="", encoding="utf-8") as csv_file:
            writer = csv.DictWriter(csv_file, fieldnames=[key for key, _ in columns], extrasaction="ignore")
            writer.writerow(dict(columns))
            writer.writerows(table["rows"])
        print("CSV export written: {}".format(os.path.abspath(filename)))


def main():
    check_oci_version(MIN_OCI_VERSION)
    cmd = input_command_line(export_options=True, multi_profile_option=True)
    resolve_export_paths(cmd, DEFAULT_CSV_EXPORT, DEFAULT_XLSX_EXPORT)
    writer = None
    if cmd.log_file:
        writer = MyWriter(sys.stdout, cmd.log_file)
        sys.stdout = writer
    try:
        print("Script: getbilling.py  Version: {}".format(SCRIPT_VERSION))
        config, signer = create_signer(
            cmd.config_profile, cmd.is_instance_principals, cmd.is_delegation_token, cmd.is_security_token,
            interactive=(cmd.interactive_profile != ""), region=cmd.region)
        login(config, signer)
        tenant_name = GetTenantName(config, signer)
        print("Tenant: {} ({})".format(tenant_name, config["tenancy"]))
        regions = sorted(set(SubscribedRegions(config, signer)))
        if cmd.region:
            if cmd.region not in regions:
                print("Region '{}' is not subscribed in this tenancy, aborting".format(cmd.region))
                return 1
            regions = [cmd.region]
        if not regions:
            print("No subscribed regions found, aborting")
            return 1
        print("Regions to scan: {}".format(", ".join(regions)))
        compartments = GetFullCompartments(config, signer)
        selected_id = None
        if cmd.compartment:
            selected = FindCompartment(compartments, cmd.compartment)
            if selected is None:
                print("Compartment '{}' not found, aborting".format(cmd.compartment))
                return 1
            selected_id = selected.details.id
            print("Compartment filter: {}".format(selected.fullpath))
        scan_compartments = compartments_to_scan(compartments, selected_id)
        host_rows, donor_rows, errors = [], [], []
        today = datetime.now(timezone.utc).date()
        with ThreadPoolExecutor(max_workers=len(regions)) as executor:
            futures = {executor.submit(scan_region, config, signer, region, scan_compartments, today): region
                       for region in regions}
            for future in as_completed(futures):
                region, hosts, donors, gaps = future.result()
                host_rows.extend(hosts)
                donor_rows.extend(donors)
                errors.extend((region, scope, message) for scope, message in gaps)
                print("Completed {}: {} hosts, {} billing donors".format(region, len(hosts), len(donors)))
        tables = report_tables(host_rows, donor_rows)
        if submit_profile_report(cmd, tenant_name, tables, errors=errors):
            return 1 if errors else 0
        for table in tables:
            print_table(table)
        if cmd.csv_export:
            write_csv_exports(cmd.csv_export, tables)
        if cmd.excel_export:
            write_excel_export_sheets(cmd.excel_export, tables)
            print("Excel export written: {}".format(os.path.abspath(cmd.excel_export)))
        if errors:
            print("\nWARNING: Results may be incomplete:")
            for region, scope, message in errors:
                print("  {}  {}  {}".format(region, scope, message))
        return 1 if errors else 0
    finally:
        if writer is not None:
            sys.stdout = writer.stdout
            writer.close()


if __name__ == "__main__":
    sys.exit(main())
