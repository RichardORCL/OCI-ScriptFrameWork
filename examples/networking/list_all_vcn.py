"""List VCNs and their indexed IPv4/IPv6 CIDRs using OCI Resource Search.

Searches once per subscribed region, with pagination. -rg selects one region;
-c limits results to a compartment subtree. Requests allAdditionalFields for
CIDRs. Missing indexed fields are labeled "Not returned by Search"; no VCN list
or get API is used. Search indexing can lag behind resource changes.

Minimum IAM: inspect compartments in tenancy and inspect vcns in the compartments
being scanned. Read-only; no network resources are changed.

Usage (from repository root):
    python3 examples/networking/list_all_vcn.py -cp all                 # unique tenancy + user profiles
    python3 examples/networking/list_all_vcn.py
    python3 examples/networking/list_all_vcn.py -cp MYPROFILE
    python3 examples/networking/list_all_vcn.py -rg eu-frankfurt-1
    python3 examples/networking/list_all_vcn.py -c /root/prod -log vcns.txt
"""

import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed

import oci

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from ocimodules.functions import (
    login,
    input_command_line,
    submit_profile_report,
    create_signer,
    check_oci_version,
    MyWriter,
    GetHomeRegion,
    GetTenantName,
    SubscribedRegions,
    GetFullCompartments,
    FindCompartment,
)

oci.circuit_breaker.GLOBAL_CIRCUIT_BREAKER_STRATEGY = oci.circuit_breaker.NoCircuitBreakerStrategy()

MIN_OCI_VERSION = "2.88.0"
SCRIPT_VERSION = "26.12.02"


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
    return [
        c for c in all_compartments
        if _instance_in_compartment_subtree(c.details.id, selected_compartment_id, all_compartments)
    ]


def cidr_ranges(resource):
    details = resource.additional_details or {}

    def values(*keys):
        blocks = []
        for key in keys:
            value = details.get(key)
            if isinstance(value, str):
                value = [value]
            if isinstance(value, list):
                blocks.extend(block for block in value if isinstance(block, str) and block)
        return ", ".join(dict.fromkeys(blocks)) or "Not returned by Search"

    return (
        values("cidrBlocks", "cidrBlock"),
        values("ipv6CidrBlocks", "byoipv6CidrBlocks", "ipv6PrivateCidrBlocks"),
    )


def scan_region(config, signer, region, compartments):
    regional_config = dict(config)
    regional_config["region"] = region
    search = oci.resource_search.ResourceSearchClient(regional_config, signer=signer)
    paths = {comp.details.id: comp.fullpath for comp in compartments}
    query = oci.resource_search.models.StructuredSearchDetails(
        type="Structured",
        query="query vcn resources return allAdditionalFields",
        matching_context_type="NONE",
    )
    try:
        resources = oci.pagination.list_call_get_all_results(
            search.search_resources,
            search_details=query,
            limit=1000,
            retry_strategy=oci.retry.DEFAULT_RETRY_STRATEGY,
        ).data
    except oci.exceptions.ServiceError as error:
        return [], [(region, "Resource Search", "HTTP {}: {}".format(error.status, error.code))]

    rows = []
    seen = set()
    for resource in resources:
        if resource.compartment_id not in paths or resource.identifier in seen:
            continue
        seen.add(resource.identifier)
        ipv4, ipv6 = cidr_ranges(resource)
        rows.append((region, paths[resource.compartment_id], resource.display_name or resource.identifier, ipv4, ipv6))
    return rows, []


def print_vcns(rows):
    headers = ("Region", "Compartment", "VCN name", "IPv4 CIDRs", "IPv6 CIDRs")
    widths = [max(len(headers[i]), max((len(row[i]) for row in rows), default=0)) for i in range(len(headers))]
    template = "  ".join("{:<" + str(width) + "}" for width in widths)
    print()
    print(template.format(*headers))
    print(template.format(*("-" * width for width in widths)))
    for row in sorted(rows):
        print(template.format(*row))
    print("\nTotal VCNs: {}".format(len(rows)))


def main():
    check_oci_version(MIN_OCI_VERSION)
    cmd = input_command_line(multi_profile_option=True)
    writer = None
    if cmd.log_file:
        writer = MyWriter(sys.stdout, cmd.log_file)
        sys.stdout = writer

    try:
        print("Application Version: {}".format(SCRIPT_VERSION))
        config, signer = create_signer(
            cmd.config_profile, cmd.is_instance_principals, cmd.is_delegation_token, cmd.is_security_token,
            interactive=(cmd.interactive_profile != ""), region=cmd.region,
        )
        login(config, signer)
        tenant_name = GetTenantName(config, signer)
        print("Tenant Name: {} ({})".format(tenant_name, config["tenancy"]))
        print("Home Region: {}".format(GetHomeRegion(config, signer)))
        regions = sorted(SubscribedRegions(config, signer))
        print("Subscribed Regions: {}".format(", ".join(regions)))
        if cmd.region:
            if cmd.region not in regions:
                print("Region '{}' is not subscribed in this tenancy, aborting".format(cmd.region))
                return 1
            regions = [cmd.region]
        if not regions:
            print("No subscribed regions found, aborting")
            return 1
        print("Scanning Regions: {}".format(", ".join(regions)))

        compartments = GetFullCompartments(config, signer)
        selected_id = None
        if cmd.compartment:
            selected = FindCompartment(compartments, cmd.compartment)
            if selected is None:
                print("Compartment '{}' not found, aborting".format(cmd.compartment))
                return 1
            selected_id = selected.details.id
            print("Working Compartment: {} ({})".format(selected.fullpath, selected_id))
        scan_compartments = compartments_to_scan(compartments, selected_id)
        print("Compartments to scan: {}".format(len(scan_compartments)))

        rows = []
        errors = []
        with ThreadPoolExecutor(max_workers=len(regions)) as executor:
            futures = {
                executor.submit(scan_region, config, signer, region, scan_compartments): region
                for region in regions
            }
            for future in as_completed(futures):
                region_rows, region_errors = future.result()
                rows.extend(region_rows)
                errors.extend(region_errors)
                print("Completed {}: {} VCNs".format(futures[future], len(region_rows)))
        columns = [("region", "Region"), ("compartment", "Compartment"),
                   ("vcn_name", "VCN name"), ("ipv4", "IPv4 CIDRs"), ("ipv6", "IPv6 CIDRs")]
        if submit_profile_report(cmd, tenant_name, [{
            "title": "VCNs", "export_columns": columns,
            "rows": [dict(zip((key for key, _ in columns), row)) for row in rows],
        }], errors=errors):
            return 1 if errors else 0
        print_vcns(rows)
        if errors:
            print("\nWARNING: Results are incomplete; these regional searches failed:")
            for region, path, message in sorted(errors):
                print("  {}  {}  {}".format(region, path, message))
        return 1 if errors else 0
    finally:
        if writer is not None:
            sys.stdout = writer.stdout
            writer.close()


if __name__ == "__main__":
    sys.exit(main())
