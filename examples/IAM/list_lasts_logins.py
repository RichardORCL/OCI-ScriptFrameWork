"""List OCI users with account status, last login (UTC), and elapsed whole days.

Scans identity domains in all accessible compartments and includes legacy IAM
users once. No timestamp means "No login recorded", not proof of no past login.
Identity data is tenancy-wide: use the home region unless -rg is supplied.
-c limits domains to a compartment subtree; legacy IAM users belong to the root.

Minimum access: inspect compartments, domains and users in the tenancy, plus
permission to read users and their user-state extension in each identity domain
(for example, the identity domain User Administrator role or equivalent access).
Skipped compartments/domains are reported, so partial results are visible.
Legacy IAM discovery uses Resource Search followed by get_user; Search indexing
can lag behind changes. Identity-domain users use the SCIM API.
-cp all combines unique tenancy/user profiles with a Tenancy name column.

Usage (from repository root):
    python3 examples/IAM/list_lasts_logins.py
    python3 examples/IAM/list_lasts_logins.py -cp MYPROFILE
    python3 examples/IAM/list_lasts_logins.py -cp all
    python3 examples/IAM/list_lasts_logins.py -c /root/prod
    python3 examples/IAM/list_lasts_logins.py -log user_logins.txt
"""

import os
import sys
from datetime import datetime, timezone

import oci

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from ocimodules.functions import (
    login,
    input_command_line,
    submit_profile_report,
    search_resource_details,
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
SCRIPT_VERSION = "26.12.03"
EXPORT_COLUMNS = [("domain", "Identity domain"), ("name", "User name"),
                  ("status", "Status"),
                  ("last_login", "Last login (UTC)"), ("days_ago", "Days ago")]

USER_STATE = "urn:ietf:params:scim:schemas:oracle:idcs:extension:userState:User"
USER_STATE_PROPERTY = "urn_ietf_params_scim_schemas_oracle_idcs_extension_user_state_user"


def paginate(operation, **kwargs):
    return oci.pagination.list_call_get_all_results(
        operation, retry_strategy=oci.retry.DEFAULT_RETRY_STRATEGY, **kwargs
    ).data


def login_columns(value, now):
    """Normalize RFC3339/SDK timestamps and calculate complete elapsed days."""
    if not value:
        return "No login recorded", "-"
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return "Invalid login timestamp", "-"
    if not isinstance(value, datetime):
        return "Invalid login timestamp", "-"
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    value = value.astimezone(timezone.utc)
    return value.strftime("%Y-%m-%d %H:%M:%S"), max(0, (now - value).days)


def list_domain_users(client):
    """SCIM pagination uses startIndex, and login time is returned=request."""
    start = 1
    while True:
        data = client.list_users(
            attributes="id,ocid,userName,active,{}:lastSuccessfulLoginDate".format(USER_STATE),
            start_index=start,
            count=500,
            retry_strategy=oci.retry.DEFAULT_RETRY_STRATEGY,
        ).data
        users = data.resources or []
        yield from users
        start += len(users)
        if not users or (data.total_results is not None and start > data.total_results):
            break


def _instance_in_compartment_subtree(instance_compartment_id, selected_compartment_id, compartments):
    if instance_compartment_id == selected_compartment_id:
        return True
    path_by_id = {c.details.id: c.fullpath for c in compartments}
    selected_path = path_by_id.get(selected_compartment_id)
    instance_path = path_by_id.get(instance_compartment_id)
    if not selected_path or not instance_path:
        return instance_compartment_id == selected_compartment_id
    return instance_path == selected_path or instance_path.startswith(selected_path + "/")


def collect_users(identity, config, signer, compartments, selected_id):
    records = {}
    warnings = []
    seen_domains = set()
    scan_compartments = [
        c for c in compartments
        if not selected_id or _instance_in_compartment_subtree(c.details.id, selected_id, compartments)
    ]
    for comp in scan_compartments:
        try:
            domains = paginate(identity.list_domains, compartment_id=comp.details.id)
        except oci.exceptions.ServiceError as error:
            if error.status not in (403, 404):
                raise
            warnings.append("{}: cannot list domains (HTTP {})".format(comp.fullpath, error.status))
            continue
        for domain in domains:
            if domain.id in seen_domains:
                continue
            seen_domains.add(domain.id)
            label = domain.display_name or domain.id
            if domain.lifecycle_state != "ACTIVE":
                warnings.append("{}: domain is {}; skipped".format(label, domain.lifecycle_state))
                continue
            endpoint = domain.url or domain.home_region_url
            if not endpoint:
                warnings.append("{}: domain has no endpoint; skipped".format(label))
                continue
            domain_config = dict(config)
            domain_config["region"] = domain.home_region or config["region"]
            client = oci.identity_domains.IdentityDomainsClient(
                domain_config, signer=signer, service_endpoint=endpoint
            )
            try:
                for user in list_domain_users(client):
                    state = getattr(user, USER_STATE_PROPERTY, None)
                    records[user.ocid or (domain.id, user.id)] = {
                        "domain": label,
                        "name": user.user_name or user.id,
                        "status": "ACTIVE" if user.active is True else "INACTIVE" if user.active is False else "UNKNOWN",
                        "last_login": getattr(state, "last_successful_login_date", None),
                    }
            except oci.exceptions.ServiceError as error:
                if error.status not in (403, 404):
                    raise
                warnings.append("{}: cannot finish listing users (HTTP {})".format(label, error.status))

    # Domain users have already been read through SCIM. Only use the legacy IAM
    # endpoint for other OCIDs; GetUser can return 404 for valid domain users.
    if not selected_id or selected_id == config["tenancy"]:
        users, errors = search_resource_details(
            config, signer, config["region"], "user",
            lambda hit, strategy: identity.get_user(hit.identifier, retry_strategy=strategy).data,
            exclude_ids=records,
        )
        warnings.extend("{}: {}".format(scope, message) for scope, message in errors)
        for user in users:
            records[user.id] = {
                "domain": "Federated IAM" if user.identity_provider_id else "Legacy IAM",
                "name": user.name or user.id,
                "status": user.lifecycle_state or "UNKNOWN",
                "last_login": user.last_successful_login_time,
            }
    return list(records.values()), warnings


def user_rows(records, now):
    rows = []
    for record in sorted(records, key=lambda r: (r["domain"].casefold(), r["name"].casefold())):
        date, days = login_columns(record["last_login"], now)
        rows.append(dict(record, status=record.get("status") or "UNKNOWN", last_login=date, days_ago=days))
    return rows


def print_users(records, now):
    rows = [tuple(str(row[key]) for key, _ in EXPORT_COLUMNS) for row in user_rows(records, now)]
    headers = tuple(title for _, title in EXPORT_COLUMNS)
    widths = [max(len(headers[i]), max((len(row[i]) for row in rows), default=0)) for i in range(len(headers))]
    template = "  ".join("{:<" + str(width) + "}" for width in widths)
    print()
    print(template.format(*headers))
    print(template.format(*("-" * width for width in widths)))
    for row in rows:
        print(template.format(*row))
    print("\nUsers listed: {}".format(len(rows)))
    print("Days ago counts complete 24-hour periods as of {}.".format(now.strftime("%Y-%m-%d %H:%M:%S UTC")))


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
        home_region = GetHomeRegion(config, signer)
        regions = SubscribedRegions(config, signer)
        if cmd.region and cmd.region not in regions:
            print("Region '{}' is not subscribed in this tenancy, aborting".format(cmd.region))
            return 1
        regional_config = dict(config)
        regional_config["region"] = cmd.region or home_region
        print("Identity Region: {}".format(regional_config["region"]))
        compartments = GetFullCompartments(regional_config, signer)
        selected_id = None
        if cmd.compartment:
            selected = FindCompartment(compartments, cmd.compartment)
            if selected is None:
                print("Compartment '{}' not found, aborting".format(cmd.compartment))
                return 1
            selected_id = selected.details.id
            print("Working Compartment: {}".format(selected.fullpath))
        identity = oci.identity.IdentityClient(regional_config, signer=signer)
        records, warnings = collect_users(identity, regional_config, signer, compartments, selected_id)
        now = datetime.now(timezone.utc)
        if submit_profile_report(cmd, tenant_name, [{
            "title": "User last logins", "export_columns": EXPORT_COLUMNS,
            "rows": user_rows(records, now), "int_columns": ["days_ago"],
        }], errors=warnings):
            return 1 if warnings else 0
        print_users(records, now)
        if warnings:
            print("\nWARNING: Results may be incomplete:")
            for warning in warnings:
                print("  {}".format(warning))
        return 1 if warnings else 0
    finally:
        if writer is not None:
            sys.stdout = writer.stdout
            writer.close()


if __name__ == "__main__":
    sys.exit(main())
