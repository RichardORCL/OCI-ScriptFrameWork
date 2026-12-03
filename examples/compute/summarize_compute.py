"""Summarize Compute capacity for the selected OCI config profile (DEFAULT by default).

Use -cp PROFILE for one profile or -cp all for the framework's combined summary,
with one row per unique tenancy + user pair and a Tenancy name column. Different
users in the same tenancy remain separate rows; counts reflect each profile's
access and must not be added together as distinct tenancy resources. Batch mode
selects API/session auth per profile and continues after profile failures.

Instances includes every state except TERMINATED. Running OCPUs and RAM (GB)
are configured capacity of RUNNING instances, not measured CPU/memory utilization.
Uses one paginated Resource Search query per region across all compartments.
Search is eventually consistent; recent changes may not appear immediately.
Only RUNNING instances missing indexed capacity fields need get_instance calls
(up to four concurrent calls per region). No per-compartment instance lists.
Missing shape values and failed queries/detail requests mark results PARTIAL.
Minimum IAM: inspect instances throughout the tenancy, read instances for the
get_instance fallback, inspect compartments when using -c, plus permission to get
the tenancy and list its region subscriptions. No writes.

Usage (from repository root):
    python examples/compute/summarize_compute.py                         # DEFAULT profile
    python examples/compute/summarize_compute.py -cp all                 # combined profile summaries
    python examples/compute/summarize_compute.py -rg eu-frankfurt-1       # only this region for DEFAULT
    python examples/compute/summarize_compute.py -c /root/prod -log run.txt
    python examples/compute/summarize_compute.py -cp MYPROFILE           # only this profile's tenancy
    python examples/compute/summarize_compute.py -st -cp MYSESSION       # force session authentication
    python examples/compute/summarize_compute.py --interactive MYSESSION # browser login for one profile
    python examples/compute/summarize_compute.py -ip                     # instance principal's tenancy
    python examples/compute/summarize_compute.py -dt                     # delegation token's tenancy

The standard SDK config lookup is used (~/.oci/config, then OCI_CONFIG_FILE,
then ~/.oraclebmc/config). -log includes resource names and tenancy OCIDs.
"""

import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed

import oci

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from ocimodules.functions import (
    login, input_command_line, create_signer, check_oci_version, MyWriter,
    GetTenantName, SubscribedRegions, GetFullCompartments, FindCompartment,
    submit_profile_report,
)

oci.circuit_breaker.GLOBAL_CIRCUIT_BREAKER_STRATEGY = oci.circuit_breaker.NoCircuitBreakerStrategy()

MIN_OCI_VERSION = "2.88.0"
SCRIPT_VERSION = "26.12.03"


SUMMARY_COLUMNS = [
    ("profile", "Profile"), ("instances", "Instances"), ("running", "Running"),
    ("ocpus", "Running OCPUs"), ("ram", "Running RAM (GB)"),
    ("missing", "Missing shape"), ("errors", "Scan errors"), ("status", "Status"),
]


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


def empty_totals():
    return dict(instances=0, running=0, ocpus=0.0, ram=0.0, missing=0, errors=0)


def _search_sizes(resource):
    details = resource.additional_details or {}
    shape = details.get("shapeConfig") or {}
    if not isinstance(shape, dict):
        shape = {}

    def number(value):
        try:
            value = float(value)
            return value if 0 <= value < float("inf") else None
        except (TypeError, ValueError):
            return None

    return (number(shape.get("ocpus", details.get("ocpus"))),
            number(shape.get("memoryInGBs", details.get("memoryInGBs"))))


def scan_region(config, signer, region, compartment_ids):
    totals = empty_totals()
    regional_config = dict(config)
    regional_config["region"] = region
    search = oci.resource_search.ResourceSearchClient(
        regional_config, signer=signer, retry_strategy=oci.retry.DEFAULT_RETRY_STRATEGY)
    query = oci.resource_search.models.StructuredSearchDetails(
        type="Structured", matching_context_type="NONE",
        query="query instance resources return allAdditionalFields")
    try:
        resources = oci.pagination.list_call_get_all_results(
            search.search_resources, search_details=query, limit=1000,
            retry_strategy=oci.retry.DEFAULT_RETRY_STRATEGY).data
    except oci.exceptions.ServiceError as error:
        totals["errors"] += 1
        print("  Search failed in {}: HTTP {} ({})".format(region, error.status, error.code))
        return totals

    seen = set()
    missing = []

    def add_capacity(ocpus, ram):
        if ocpus is None or ram is None:
            totals["missing"] += 1
        if ocpus is not None:
            totals["ocpus"] += ocpus
        if ram is not None:
            totals["ram"] += ram

    for resource in resources:
        if compartment_ids is not None and resource.compartment_id not in compartment_ids:
            continue
        # Search can return title-case states ("Running"), unlike Compute's
        # uppercase enum values. Normalize before applying lifecycle filters.
        state = (resource.lifecycle_state or "").strip().upper()
        if resource.identifier in seen or state == "TERMINATED":
            continue
        seen.add(resource.identifier)
        totals["instances"] += 1
        if state != "RUNNING":
            continue
        totals["running"] += 1
        ocpus, ram = _search_sizes(resource)
        if ocpus is None or ram is None:
            missing.append((resource.identifier, ocpus, ram))
        else:
            add_capacity(ocpus, ram)

    if missing:
        print("  {}: fetching capacity for {} instance(s) missing Search fields".format(
            region, len(missing)))
        compute = oci.core.ComputeClient(
            regional_config, signer=signer, retry_strategy=oci.retry.DEFAULT_RETRY_STRATEGY)
        with ThreadPoolExecutor(max_workers=4) as executor:
            futures = {executor.submit(compute.get_instance, identifier): (ocpus, ram)
                       for identifier, ocpus, ram in missing}
            for future in as_completed(futures):
                ocpus, ram = futures[future]
                try:
                    shape = future.result().data.shape_config
                    if ocpus is None:
                        ocpus = getattr(shape, "ocpus", None)
                    if ram is None:
                        ram = getattr(shape, "memory_in_gbs", None)
                except Exception as error:
                    totals["errors"] += 1
                    print("  Capacity lookup failed in {} ({})".format(region, type(error).__name__))
                add_capacity(ocpus, ram)
    return totals


def scan_tenancy(config, signer, cmd):
    regions = sorted(set(SubscribedRegions(config, signer)))
    if cmd.region:
        if cmd.region not in regions:
            raise ValueError("Requested region is not subscribed in this tenancy")
        regions = [cmd.region]
    if not regions:
        raise ValueError("No subscribed regions returned")

    compartment_ids = None
    missing_compartments = set()
    if cmd.compartment:
        # The shared compartment helper prints errors and returns root-only on
        # discovery failure. Verify discovery separately so that a swallowed error
        # or an inaccessible parent cannot produce a complete-looking total.
        identity = oci.identity.IdentityClient(config, signer=signer)
        discovered = oci.pagination.list_call_get_all_results(
            identity.list_compartments,
            compartment_id=config["tenancy"], compartment_id_in_subtree=True,
            access_level="ANY", retry_strategy=oci.retry.DEFAULT_RETRY_STRATEGY).data
        compartments = GetFullCompartments(config, signer)
        missing_compartments = {c.id for c in discovered if c.lifecycle_state == "ACTIVE"} - {
            c.details.id for c in compartments}
        if missing_compartments:
            print("  Warning: {} active compartment(s) missing from compartment tree".format(
                len(missing_compartments)))
        selected = FindCompartment(compartments, cmd.compartment)
        if selected is None:
            raise ValueError("Requested compartment not found in this tenancy")
        compartments = compartments_to_scan(compartments, selected.details.id)
        compartment_ids = {c.details.id for c in compartments}
    print("Regions: {} | Scope: {}".format(
        ", ".join(regions), cmd.compartment or "all accessible compartments"))
    totals = empty_totals()
    totals["errors"] = len(missing_compartments)
    with ThreadPoolExecutor(max_workers=len(regions)) as executor:
        futures = {executor.submit(scan_region, config, signer, region,
                                   compartment_ids): region for region in regions}
        for future in as_completed(futures):
            try:
                result = future.result()
            except Exception as error:
                totals["errors"] += 1
                print("  Region {} failed ({})".format(futures[future], type(error).__name__))
                continue
            print("  Finished region: {}".format(futures[future]))
            for key in totals:
                totals[key] += result[key]
    totals["status"] = "PARTIAL" if totals["errors"] or totals["missing"] else "SCANNED"
    return totals


def main():
    check_oci_version(MIN_OCI_VERSION)
    cmd = input_command_line(multi_profile_option=True)
    writer = None
    if cmd.log_file:
        writer = MyWriter(sys.stdout, cmd.log_file)
        sys.stdout = writer
    try:
        print("Script: summarize_compute.py  Version: {}".format(SCRIPT_VERSION))
        print("OCPU/RAM = configured capacity of RUNNING instances; Instances excludes TERMINATED.")
        config, signer = create_signer(
            cmd.config_profile, cmd.is_instance_principals, cmd.is_delegation_token, cmd.is_security_token,
            interactive=bool(cmd.interactive_profile), region=cmd.region)
        login(config, signer)
        tenant_name = GetTenantName(config, signer)
        print("Tenant Name: {} ({})".format(tenant_name, config["tenancy"]))
        try:
            totals = scan_tenancy(config, signer, cmd)
        except Exception as error:
            print("Profile '{}' failed: {}".format(cmd.config_profile, error))
            return 1
        row = dict(totals, profile=cmd.config_profile)
        partial = totals["status"] != "SCANNED"
        warnings = ["PARTIAL summary: {} scan errors; {} running instances missing shape data. "
                    "Totals may be incomplete.".format(totals["errors"], totals["missing"])] if partial else []
        if submit_profile_report(cmd, tenant_name, [{
            "title": "Compute capacity summary", "export_columns": SUMMARY_COLUMNS,
            "rows": [row], "int_columns": ["instances", "running", "missing", "errors"],
            "float_columns": ["ocpus", "ram"],
        }], errors=warnings):
            return 1 if partial else 0

        print("\nCompute summary (accessible resources within selected scope)")
        columns = [("tenancy_name", "Tenancy name")] + SUMMARY_COLUMNS
        row["tenancy_name"] = tenant_name
        headers = [header for _, header in columns]
        values = [format(row[key], ".2f") if key in ("ocpus", "ram") else str(row[key])
                  for key, _ in columns]
        widths = [max(len(header), len(value)) for header, value in zip(headers, values)]
        for line in (headers, values):
            print(" | ".join(value.ljust(width) for value, width in zip(line, widths)))
        print("Resource Search is eventually consistent; recent changes may not appear immediately.")
        print("SCANNED reflects the selected profile's access. PARTIAL totals are lower bounds.")
        return 1 if partial else 0
    finally:
        if writer is not None:
            sys.stdout = writer.stdout
            writer.close()


if __name__ == "__main__":
    sys.exit(main())
