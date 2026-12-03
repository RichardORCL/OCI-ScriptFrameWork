"""
List boot and block volumes that are not attached to a compute instance.

Discovery uses paginated OCI Resource Search, followed by service get APIs for
live details. Search indexing can lag behind resource changes. Service list APIs
remain for relationships or data not covered by resource discovery.

Scans subscribed regions in parallel (one thread per region), with at most four
attachment workers per region. Search discovers candidates first; empty regions
skip attachment scans. Attached IDs are excluded before fetching volume details.
Boot volumes attached as data disks are also excluded. A volume is unattached when no compute
VolumeAttachment / BootVolumeAttachment references it with lifecycle ATTACHING, ATTACHED or
DETACHING. Attachments are read from ALL compartments (also outside -c), because an
attachment lives in the instance's compartment, which can differ from the volume's.

Output columns: region, volume type, compartment path, display name, size (GB),
VPU per GB, owner (from defined tags via get_owner / ~/.oci/config), age in days
(from the volume object's time_created).

Usage (from repository root):
    python examples/blockvolume/list_unattached_volumes.py -cp all                 # unique tenancy + user profiles
    python examples/blockvolume/list_unattached_volumes.py
    python examples/blockvolume/list_unattached_volumes.py -rg eu-frankfurt-1
    python examples/blockvolume/list_unattached_volumes.py -c /root/prod -log unattached.txt
    python examples/blockvolume/list_unattached_volumes.py -csv report
    python examples/blockvolume/list_unattached_volumes.py -excel report
    python examples/blockvolume/list_unattached_volumes.py -minage 90

Excel export requires: pip install openpyxl
"""

import csv
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

import oci
from oci.retry import RetryStrategyBuilder

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from ocimodules.functions import (
    login,
    input_command_line,
    submit_profile_report,
    search_region_resources,
    create_signer,
    check_oci_version,
    MyWriter,
    GetTenantName,
    SubscribedRegions,
    GetFullCompartments,
    FindCompartment,
    get_owner,
    resolve_export_paths,
    write_excel_export_file,
)

EXCEL_INT_COLUMNS = frozenset({"size_gb", "vpu", "age"})

oci.circuit_breaker.GLOBAL_CIRCUIT_BREAKER_STRATEGY = oci.circuit_breaker.NoCircuitBreakerStrategy()

MIN_OCI_VERSION = "2.88.0"
SCRIPT_VERSION = "26.12.03"
DEFAULT_CSV_EXPORT = "unattached_volumes.csv"
DEFAULT_XLSX_EXPORT = "unattached_volumes.xlsx"

EXPORT_COLUMNS = [
    ("region", "Region"),
    ("type", "Type"),
    ("compartment_path", "Compartment"),
    ("name", "Volume name"),
    ("size_gb", "SizeGB"),
    ("vpu", "VPU"),
    ("age", "Days"),
    ("owner", "Owner"),
    ("volume_id", "Volume OCID"),
    ("lifecycle_state", "State"),
]

_region_throttle_active = {}
_region_throttle_lock = threading.Lock()

THROTTLE_RETRY_STRATEGY = RetryStrategyBuilder(
    max_attempts_check=True,
    max_attempts=15,
    total_elapsed_time_check=False,
    retry_max_wait_between_calls=120,
    retry_base_sleep_time=5,
    backoff_type=oci.retry.BACKOFF_FULL_JITTER_EQUAL_ON_THROTTLE_VALUE,
).add_service_error_check(
    service_error_retry_config=oci.retry.retry_checkers.RETRYABLE_STATUSES_AND_CODES,
).get_retry_strategy()

MANUAL_429_MAX_ATTEMPTS = 12
MANUAL_429_BASE_SLEEP = 8
ATTACHMENT_WORKERS = 4

# Attachment states that mean the volume is (still) in use by an instance
ATTACHED_STATES = frozenset({"ATTACHING", "ATTACHED", "DETACHING"})


class ScanProgress:
    """Progress across all (region, compartment) pairs: compartments * regions = 100%."""

    def __init__(self, compartment_count, region_count):
        self.total = compartment_count * region_count
        self.done = 0
        self._lock = threading.Lock()

    def compartment_finished(self, region, compartment_path):
        with self._lock:
            self.done += 1
            self._print_progress(region, compartment_path)

    def skip_remaining_compartments(self, region, count, reason=""):
        """When a whole region cannot be scanned, advance progress for its compartments."""
        if count <= 0:
            return
        with self._lock:
            self.done += count
            label = reason if reason else "skipped"
            self._print_progress(region, label)

    def _print_progress(self, region, detail):
        if self.total <= 0:
            pct = 100.0
        else:
            pct = 100.0 * self.done / self.total
        print(
            "Progress: {:5.1f}% ({}/{})  {}  {}".format(
                pct, self.done, self.total, region, _truncate(str(detail), 36)
            ),
            end="\r",
            flush=True,
        )


def mark_region_throttled(region):
    with _region_throttle_lock:
        _region_throttle_active[region] = True


def retry_strategy_for_region(region):
    with _region_throttle_lock:
        if _region_throttle_active.get(region):
            return THROTTLE_RETRY_STRATEGY
    return oci.retry.DEFAULT_RETRY_STRATEGY


def region_worker_count(regions):
    return max(1, len(regions))


def call_with_manual_429_retry(operation, region):
    last_error = None
    for attempt in range(MANUAL_429_MAX_ATTEMPTS):
        try:
            strategy = retry_strategy_for_region(region)
            return operation(strategy)
        except oci.exceptions.ServiceError as e:
            last_error = e
            if e.status == 429:
                mark_region_throttled(region)
                if attempt < MANUAL_429_MAX_ATTEMPTS - 1:
                    time.sleep(min(120, MANUAL_429_BASE_SLEEP * (2 ** attempt)))
                    continue
            raise
    if last_error:
        raise last_error


def paginate(region, list_func, **kwargs):
    def _call(strategy):
        return oci.pagination.list_call_get_all_results(
            list_func, retry_strategy=strategy, **kwargs
        ).data

    return call_with_manual_429_retry(_call, region)


def format_volume_age_days(time_created):
    """Age in whole days from OCI volume.time_created (boot or block volume object)."""
    if time_created is None or not isinstance(time_created, datetime):
        return "-"
    dt = time_created
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    days = (datetime.now(timezone.utc) - dt.astimezone(timezone.utc)).days
    if days < 0:
        return "0"
    return str(days)


def vpu_display(volume):
    vpu = volume.vpus_per_gb
    if vpu is None and getattr(volume, "auto_tuned_vpus_per_gb", None) is not None:
        return str(volume.auto_tuned_vpus_per_gb) + " (auto)"
    if vpu is None:
        return "-"
    return str(vpu)


def compartments_to_scan(all_compartments, selected_compartment_id):
    if not selected_compartment_id:
        return all_compartments
    return [
        c for c in all_compartments
        if _instance_in_compartment_subtree(c.details.id, selected_compartment_id, all_compartments)
    ]


def get_availability_domains(identity, tenancy_id, region):
    return paginate(
        region,
        identity.list_availability_domains,
        compartment_id=tenancy_id,
    )


def attached_volume_ids(compute, compartment_id, region, availability_domains):
    """Keep successful results even when another attachment list is denied."""
    block_ids, boot_ids, errors = set(), set(), []
    try:
        attachments = paginate(region, compute.list_volume_attachments, compartment_id=compartment_id)
        block_ids.update(attachment.volume_id for attachment in attachments
                         if attachment.lifecycle_state in ATTACHED_STATES and attachment.volume_id)
    except oci.exceptions.ServiceError as error:
        errors.append("data attachments: HTTP {} ({})".format(error.status, error.code))

    for ad in availability_domains:
        try:
            attachments = paginate(
                region, compute.list_boot_volume_attachments,
                availability_domain=ad.name, compartment_id=compartment_id)
            boot_ids.update(attachment.boot_volume_id for attachment in attachments
                            if attachment.lifecycle_state in ATTACHED_STATES and attachment.boot_volume_id)
        except oci.exceptions.ServiceError as error:
            errors.append("boot attachments ({}): HTTP {} ({})".format(ad.name, error.status, error.code))
    return block_ids, boot_ids, errors


def collect_region_attachments(region, config, signer, availability_domains, all_compartments, progress):
    """Read live attachments in ALL compartments, with a client per worker.

    Even with -c, the attached instance can live outside the volume's subtree.
    Gaps are returned explicitly: unreadable attachments prevent certainty that
    remaining candidates are unattached. Never use Search to omit compartments.
    """
    block_ids, boot_ids, gaps = set(), set(), []
    if not all_compartments:
        return block_ids, boot_ids, gaps
    regional_config = dict(config)
    regional_config["region"] = region
    worker_state = threading.local()

    def scan(compartment):
        if not hasattr(worker_state, "compute"):
            worker_state.compute = oci.core.ComputeClient(dict(regional_config), signer=signer)
        return attached_volume_ids(worker_state.compute, compartment.details.id, region, availability_domains)

    with ThreadPoolExecutor(max_workers=min(ATTACHMENT_WORKERS, len(all_compartments))) as executor:
        futures = {executor.submit(scan, comp): comp for comp in all_compartments}
        for future in as_completed(futures):
            comp = futures[future]
            comp_block, comp_boot, errors = future.result()
            block_ids.update(comp_block)
            boot_ids.update(comp_boot)
            gaps.extend((comp.fullpath, message) for message in errors)
            progress.compartment_finished(region, "attachments " + comp.fullpath)
    return block_ids, boot_ids, gaps



def _volume_row(region, volume_type, compartment_path, volume, config, config_profile):
    owner_info = get_owner(volume.defined_tags, config=config, config_profile=config_profile)
    return {
        "region": region,
        "type": volume_type,
        "compartment_path": compartment_path,
        "name": volume.display_name or "",
        "size_gb": volume.size_in_gbs if volume.size_in_gbs is not None else "-",
        "vpu": vpu_display(volume),
        "owner": owner_info.get("owner") or "-",
        "age": format_volume_age_days(getattr(volume, "time_created", None)),
        "volume_id": volume.id,
        "lifecycle_state": volume.lifecycle_state,
    }


def scan_region(config, signer, tenancy_id, region, compartments_to_check, all_compartments,
                config_profile, progress, min_age_days=0):
    paths = {comp.details.id: comp.fullpath for comp in compartments_to_check}
    work_count = len(compartments_to_check) + len(all_compartments)
    candidates, errors = {}, []
    # Only Search summaries are needed until attachment IDs have been excluded.
    for resource_type, volume_type in (("volume", "block"), ("bootvolume", "boot")):
        try:
            hits = []
            if paths:
                hits = call_with_manual_429_retry(
                    lambda strategy: search_region_resources(
                        config, signer, region, resource_type, compartment_ids=paths, retry_strategy=strategy),
                    region,
                )
        except oci.exceptions.ServiceError as error:
            errors.append(("/region", "Search {}: HTTP {} ({})".format(resource_type, error.status, error.code)))
            hits = []
        # Creation time is immutable. Unknown indexed dates still need a live
        # get; the existing final age filter checks those after enrichment.
        candidates[volume_type] = []
        for hit in hits:
            age = format_volume_age_days(hit.time_created)
            if min_age_days > 0 and age != "-" and int(age) < min_age_days:
                continue
            candidates[volume_type].append(hit)

    if not any(candidates.values()):
        progress.skip_remaining_compartments(region, work_count, "No candidate volumes")
        return region, [], errors, []

    regional_config = dict(config)
    regional_config["region"] = region
    availability_domains = []
    if candidates["boot"]:
        identity = oci.identity.IdentityClient(regional_config, signer=signer)
        try:
            availability_domains = get_availability_domains(identity, tenancy_id, region)
        except oci.exceptions.ServiceError as error:
            message = "availability domains: HTTP {} ({})".format(error.status, error.code)
            progress.skip_remaining_compartments(region, work_count, "AD list failed")
            return region, [], errors + [("/region", message)], [("/region", message)]
        # Boot attachments cannot span ADs. Fall back to every AD if Search
        # omitted an AD or returned one that does not match the live AD list.
        candidate_ads = {hit.availability_domain for hit in candidates["boot"]}
        known_ads = {ad.name for ad in availability_domains}
        if candidate_ads and None not in candidate_ads and candidate_ads <= known_ads:
            availability_domains = [ad for ad in availability_domains if ad.name in candidate_ads]

    block_attached, boot_attached, gaps = collect_region_attachments(
        region, config, signer, availability_domains, all_compartments, progress)
    # A boot volume may be listed as a data attachment. Use the union for both
    # candidate types, regardless of which compartment contains the instance.
    attached = block_attached | boot_attached
    remaining = [(kind, hit) for kind, hits in candidates.items() for hit in hits if hit.identifier not in attached]
    rows = []
    if remaining:
        blockstorage = oci.core.BlockstorageClient(regional_config, signer=signer)
        for volume_type, hit in remaining:
            getter = blockstorage.get_boot_volume if volume_type == "boot" else blockstorage.get_volume
            try:
                volume = call_with_manual_429_retry(
                    lambda strategy: getter(hit.identifier, retry_strategy=strategy).data, region)
            except oci.exceptions.ServiceError as error:
                errors.append((paths.get(hit.compartment_id, hit.compartment_id),
                               "get {} {}: HTTP {} ({})".format(volume_type, hit.display_name or hit.identifier,
                                                               error.status, error.code)))
                continue
            if volume.compartment_id not in paths or (volume.lifecycle_state or "").upper() in ("TERMINATED", "TERMINATING", "DELETED", "DELETING"):
                continue
            rows.append(_volume_row(region, volume_type, paths[volume.compartment_id], volume, config, config_profile))
    progress.skip_remaining_compartments(region, len(compartments_to_check), "Volume candidates processed")
    return region, rows, errors, gaps



def _sorted_rows(all_rows):
    return sorted(all_rows, key=lambda r: (r["region"], r["compartment_path"], r["type"], r["name"]))


def filter_by_min_age(rows, min_age_days):
    """Keep volumes whose age (Days from time_created) is >= min_age_days."""
    if min_age_days is None or min_age_days <= 0:
        return rows
    filtered = []
    for row in rows:
        try:
            if int(row["age"]) >= min_age_days:
                filtered.append(row)
        except (TypeError, ValueError):
            continue
    return filtered


def _export_records(rows):
    records = []
    for row in rows:
        records.append({key: row.get(key, "") for key, _ in EXPORT_COLUMNS})
    return records


def write_csv_export(path, rows):
    records = _export_records(rows)
    fieldnames = [key for key, _ in EXPORT_COLUMNS]
    headers = {key: title for key, title in EXPORT_COLUMNS}
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        writer.writerow(headers)
        writer.writerows(records)


def write_excel_export(path, rows):
    write_excel_export_file(
        path,
        EXPORT_COLUMNS,
        _export_records(rows),
        sheet_title="Unattached volumes",
        int_columns=EXCEL_INT_COLUMNS,
    )


def parse_cmd():
    cmd = input_command_line(export_options=True, min_age_option=True, multi_profile_option=True)
    resolve_export_paths(cmd, DEFAULT_CSV_EXPORT, DEFAULT_XLSX_EXPORT)
    return cmd


def main():
    check_oci_version(MIN_OCI_VERSION)
    cmd = parse_cmd()

    writer = None
    if cmd.log_file:
        writer = MyWriter(sys.stdout, cmd.log_file)
        sys.stdout = writer

    try:
        print("Script: list_unattached_volumes.py  Version: {}".format(SCRIPT_VERSION))
        print("Listing boot and block volumes not attached to a compute instance...")
        print("")

        config, signer = create_signer(
            cmd.config_profile,
            cmd.is_instance_principals,
            cmd.is_delegation_token,
            cmd.is_security_token,
            interactive=(cmd.interactive_profile != ""),
            region=cmd.region,
        )
        tenancy_id = config["tenancy"]

        login(config, signer)
        tenant_name = GetTenantName(config, signer)
        print("Tenant: {} ({})".format(tenant_name, tenancy_id))

        subscribed = SubscribedRegions(config, signer)
        if cmd.region:
            if cmd.region not in subscribed:
                print("Region '{}' is not subscribed in this tenancy, aborting".format(cmd.region))
                sys.exit(1)
            regions = [cmd.region]
        else:
            regions = sorted(subscribed)

        print("Regions to scan ({}): {}".format(len(regions), ", ".join(regions)))
        print("")

        compartments = GetFullCompartments(config, signer)
        selected_compartment_id = None
        if cmd.compartment:
            selected = FindCompartment(compartments, cmd.compartment)
            if selected is None:
                print("Compartment '{}' not found, aborting".format(cmd.compartment))
                sys.exit(1)
            selected_compartment_id = selected.details.id
            print("Compartment filter: {} ({})".format(selected.fullpath, selected_compartment_id))
            print("")

        scan_compartments = compartments_to_scan(compartments, selected_compartment_id)
        workers = region_worker_count(regions)
        compartment_count = len(scan_compartments)
        region_count = len(regions)
        # attachments are read from all compartments, volumes from the scanned ones
        progress = ScanProgress(compartment_count + len(compartments), region_count)

        all_rows = []
        region_errors = []
        attachment_gaps = []

        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = {
                executor.submit(
                    scan_region,
                    config,
                    signer,
                    tenancy_id,
                    region,
                    scan_compartments,
                    compartments,
                    cmd.config_profile,
                    progress,
                    cmd.min_age_days,
                ): region
                for region in regions
            }
            for future in as_completed(futures):
                region, rows, errors, gaps = future.result()
                all_rows.extend(rows)
                for path, message in gaps:
                    attachment_gaps.append((region, path, message))
                for path, message in errors:
                    region_errors.append((region, path, message))

        if cmd.min_age_days > 0:
            before = len(all_rows)
            all_rows = filter_by_min_age(all_rows, cmd.min_age_days)
            print("")
            print("Minimum age filter: >= {} days ({} of {} unattached volumes shown)".format(
                cmd.min_age_days, len(all_rows), before))

        print("")
        print("")

        header = "{:<18} {:<6} {:<28} {:<24} {:>8} {:>6} {:>8}  {:<24}".format(
            "Region", "Type", "Compartment", "Volume name", "SizeGB", "VPU", "Days", "Owner"
        )
        print(header)
        print("-" * len(header))

        sorted_rows = _sorted_rows(all_rows)
        if submit_profile_report(cmd, tenant_name, [{
            "title": 'Unattached volumes', "export_columns": EXPORT_COLUMNS, "rows": sorted_rows,
            "display_keys": ['region', 'type', 'compartment_path', 'name', 'size_gb', 'vpu', 'age', 'owner'],
            "int_columns": EXCEL_INT_COLUMNS,
        }], errors=region_errors + [("Attachment visibility gap",) + gap for gap in attachment_gaps]):
            return
        for row in sorted_rows:
            print("{:<18} {:<6} {:<28} {:<24} {:>8} {:>6} {:>8}  {:<24}".format(
                row["region"],
                row["type"],
                _truncate(row["compartment_path"], 28),
                _truncate(row["name"], 24),
                row["size_gb"],
                _truncate(str(row["vpu"]), 6),
                row["age"],
                _truncate(row["owner"], 24),
            ))

        print("")
        total_size_gb = 0
        age_days = []
        for row in all_rows:
            try:
                total_size_gb += int(row["size_gb"])
            except (TypeError, ValueError):
                pass
            if row["age"] != "-":
                try:
                    age_days.append(int(row["age"]))
                except ValueError:
                    pass

        boot_count = sum(1 for r in all_rows if r["type"] == "boot")
        block_count = sum(1 for r in all_rows if r["type"] == "block")
        if age_days:
            avg_age = sum(age_days) / len(age_days)
            avg_age_text = "{:.1f}".format(avg_age)
        else:
            avg_age_text = "-"

        print("Total unattached volumes: {}".format(len(all_rows)))
        print("  boot: {}  block: {}".format(boot_count, block_count))
        print("  total size: {} GB".format(total_size_gb))
        print("  average age: {} days".format(avg_age_text))

        if cmd.csv_export:
            write_csv_export(cmd.csv_export, sorted_rows)
            print("CSV export written: {}".format(os.path.abspath(cmd.csv_export)))
        if cmd.excel_export:
            write_excel_export(cmd.excel_export, sorted_rows)
            print("Excel export written: {}".format(os.path.abspath(cmd.excel_export)))

        if attachment_gaps:
            print("")
            print("WARNING: volume attachments could not be read in {} compartment/region(s).".format(
                len(attachment_gaps)))
            print("Volumes attached to instances there may be listed as unattached:")
            for region, path, message in attachment_gaps[:10]:
                print("  {}  {}  {}".format(region, path, message))
            if len(attachment_gaps) > 10:
                print("  ... and {} more".format(len(attachment_gaps) - 10))
            print("")

        if region_errors:
            print("Non-fatal errors (first 10):")
            for region, path, message in region_errors[:10]:
                print("  {}  {}  {}".format(region, path, message))
            if len(region_errors) > 10:
                print("  ... and {} more".format(len(region_errors) - 10))

    finally:
        if writer is not None:
            sys.stdout = writer.stdout
            writer.close()


def _truncate(text, max_len):
    text = str(text)
    if len(text) <= max_len:
        return text
    return text[: max_len - 3] + "..."


def _instance_in_compartment_subtree(instance_compartment_id, selected_compartment_id, compartments):
    if instance_compartment_id == selected_compartment_id:
        return True
    path_by_id = {c.details.id: c.fullpath for c in compartments}
    selected_path = path_by_id.get(selected_compartment_id)
    instance_path = path_by_id.get(instance_compartment_id)
    if not selected_path or not instance_path:
        return instance_compartment_id == selected_compartment_id
    return instance_path == selected_path or instance_path.startswith(selected_path + "/")


if __name__ == "__main__":
    main()
