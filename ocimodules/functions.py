"""
Shared helper functions for OCI (Oracle Cloud Infrastructure) Python scripts.

This module handles the boilerplate that every OCI script needs:
command line parsing, authentication (config file / instance principals /
delegation token), tenancy and region discovery, compartment tree discovery
and optional logging to file.
"""

import argparse
import configparser
import csv
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import deque
from datetime import datetime

import oci

# Default profile name used by --interactive (browser based session login)
DefaultSessionProfile = "SESSION"

# Seconds to wait before retrying an API call that returned HTTP 429 (Too Many Requests)
WaitRefresh = 10

# Maximum number of retries for HTTP 429 before giving up
MaxRetries = 10

# Warn once when get_owner() is used without owner tag keys in OCI config
_get_owner_config_warning_shown = False

# argparse const for -csv / -excel when path is omitted (see resolve_export_paths)
_EXPORT_USE_DEFAULT = "__EXPORT_USE_DEFAULT__"

# Preserve script-specific arguments that a parse_cmd() may remove before parsing.
_SCRIPT_ARGUMENTS = tuple(sys.argv)
_BATCH_REPORT_ENV = "_OCI_FRAMEWORK_REPORT_PATH"


def search_region_resources(config, signer, region, resource_type, compartment_ids=None,
                            retry_strategy=oci.retry.DEFAULT_RETRY_STRATEGY):
    """Discover indexed resources once per region, with pagination and scope checks.

    Search is eventually consistent. Errors propagate rather than silently
    falling back to a tenancy-wide set of service list calls.
    """
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9]*", resource_type):
        raise ValueError("Invalid Resource Search resource type")
    regional_config = dict(config)
    regional_config["region"] = region
    client = oci.resource_search.ResourceSearchClient(regional_config, signer=signer)
    details = oci.resource_search.models.StructuredSearchDetails(
        type="Structured", matching_context_type="NONE",
        query="query {} resources return allAdditionalFields".format(resource_type),
    )
    hits = oci.pagination.list_call_get_all_results(
        client.search_resources, search_details=details, limit=1000,
        retry_strategy=retry_strategy,
    ).data
    allowed = set(compartment_ids) if compartment_ids is not None else None
    results, seen = [], set()
    for hit in hits:
        if not hit.identifier or hit.identifier in seen:
            continue
        if allowed is not None and hit.compartment_id not in allowed:
            continue
        if (hit.lifecycle_state or "").upper() in ("DELETED", "DELETING", "TERMINATED", "TERMINATING"):
            continue
        seen.add(hit.identifier)
        results.append(hit)
    return results


def search_resource_details(config, signer, region, resource_type, fetch_details,
                            compartment_ids=None, retry_strategy=oci.retry.DEFAULT_RETRY_STRATEGY,
                            exclude_ids=None):
    """Discover with Search, then fetch live details sequentially per region.

    fetch_details(summary, retry_strategy) must return the SDK resource model.
    Return (models, errors), with errors as (compartment_id, message) pairs.
    A failed search is reported under /region; failed gets remain visible even
    for HTTP 403/404. Recheck scope/state after get for moved/deleted resources.
    exclude_ids skips detail calls for resources already read from another API.
    """
    allowed = set(compartment_ids) if compartment_ids is not None else None
    try:
        hits = search_region_resources(config, signer, region, resource_type, allowed, retry_strategy)
    except oci.exceptions.ServiceError as error:
        return [], [("/region", "Search {}: HTTP {} ({})".format(resource_type, error.status, error.code))]
    resources, errors = [], []
    excluded = set(exclude_ids or ())
    for hit in hits:
        if hit.identifier in excluded:
            continue
        try:
            resource = fetch_details(hit, retry_strategy)
        except oci.exceptions.ServiceError as error:
            errors.append((hit.compartment_id, "get {} {}: HTTP {} ({})".format(
                resource_type, hit.display_name or hit.identifier, error.status, error.code)))
            continue
        if allowed is not None and resource.compartment_id not in allowed:
            continue
        if (getattr(resource, "lifecycle_state", None) or "").upper() in ("DELETED", "DELETING", "TERMINATED", "TERMINATING"):
            continue
        resources.append(resource)
    return resources, errors


def _config_file_path():
    """Use the same config search order as oci.config.from_file()."""
    default = os.path.expanduser(oci.config.DEFAULT_LOCATION)
    if os.path.isfile(default):
        return default
    configured = os.environ.get("OCI_CONFIG_FILE")
    if configured:
        return os.path.expanduser(configured)
    fallback = os.path.expanduser(oci.config.FALLBACK_DEFAULT_LOCATION)
    return fallback if os.path.isfile(fallback) else default


def unique_config_profiles(session_only=False):
    """Return (name, session_auth) once per tenancy/user, plus discovery issues.

    Respect ConfigParser DEFAULT inheritance, as the SDK does. Session identity
    comes from the token subject, never inherited API-user metadata. Prefer API
    key profiles over session aliases unless session_only is requested.
    No credentials, token contents or tenancy/user identifiers are printed.
    """
    parser = configparser.ConfigParser(interpolation=None)
    with open(_config_file_path(), encoding="utf-8") as config_file:
        parser.read_file(config_file)
    names = ([parser.default_section] if parser.defaults() else []) + parser.sections()
    candidates, issues = [], []
    for name in names:
        if name.lower() == "all":
            issues.append((name, "profile name is reserved for batch execution"))
            continue
        section = parser[name]
        is_session = bool(section.get("security_token_file", "").strip())
        if session_only and not is_session:
            continue
        tenancy = section.get("tenancy", "").strip()
        user = section.get("user", "").strip()
        if is_session:
            try:
                with open(os.path.expanduser(section["security_token_file"]), encoding="utf-8") as token_file:
                    token = token_file.read().strip()
                container = oci.auth.security_token_container.SecurityTokenContainer(None, token)
                user = container.get_jwt().get("sub", "")
            except Exception:
                issues.append((name, "cannot read session identity; refresh the session token"))
                continue
        if not tenancy or not isinstance(user, str) or not user.strip():
            issues.append((name, "missing tenancy or user identity"))
            continue
        candidates.append((name, is_session, (tenancy, user.strip())))
    profiles, seen = [], {}
    for name, is_session, identity in sorted(candidates, key=lambda item: item[1]):
        if identity in seen:
            print("Skipping profile '{}': same tenancy and user as '{}'".format(name, seen[identity]))
            continue
        seen[identity] = name
        profiles.append((name, is_session))
    return profiles, issues


def submit_profile_report(cmd, tenancy_name, tables, errors=None):
    """Submit structured results in a batch child; return False for a normal run.

    Call before printing tables or writing exports, then return from main() when
    True. Tables use write_excel_export_sheets() keys, plus optional display_keys
    and csv_suffix (for scripts producing several CSV reports). Keep rows typed.
    """
    report_path = os.environ.get(_BATCH_REPORT_ENV)
    if not report_path:
        return False
    # Sets used for numeric column declarations are not JSON serializable.
    tables = [dict(table, int_columns=list(table.get("int_columns") or []),
                   float_columns=list(table.get("float_columns") or [])) for table in tables]
    with open(report_path, "w", encoding="utf-8") as report_file:
        json.dump({"tenancy_name": tenancy_name, "tables": tables,
                   "csv_export": getattr(cmd, "csv_export", ""),
                   "excel_export": getattr(cmd, "excel_export", ""),
                   "errors": errors or []}, report_file)
    return True


def _merge_profile_report(combined, report):
    for table in report["tables"]:
        title = table["title"]
        if title not in combined:
            combined[title] = dict(table, rows=[], export_columns=[
                ("tenancy_name", "Tenancy name")] + table["export_columns"])
            if table.get("display_keys"):
                combined[title]["display_keys"] = ["tenancy_name"] + table["display_keys"]
        elif combined[title]["export_columns"][1:] != table["export_columns"]:
            raise ValueError("Inconsistent report columns for {}".format(title))
        combined[title]["rows"].extend(
            dict(row, tenancy_name=report["tenancy_name"]) for row in table["rows"])


def _write_combined_reports(combined, csv_path, excel_path):
    for table in combined.values():
        columns = table["export_columns"]
        display_keys = table.get("display_keys") or [key for key, _ in columns]
        headers = dict(columns)
        rows = sorted(table["rows"], key=lambda row: tuple(str(row.get(key, "")) for key in display_keys))
        table["rows"] = rows
        values = [[str(row.get(key, "")) for key in display_keys] for row in rows]
        widths = [max(len(headers[key]), max((len(row[i]) for row in values), default=0))
                  for i, key in enumerate(display_keys)]
        fmt = "  ".join("{:<" + str(width) + "}" for width in widths)
        print("\n{}".format(table["title"]))
        print(fmt.format(*(headers[key] for key in display_keys)))
        print(fmt.format(*("-" * width for width in widths)))
        for row in values:
            print(fmt.format(*row))
        print("Total rows: {}".format(len(rows)))
        if csv_path:
            stem, extension = os.path.splitext(csv_path)
            path = stem + table.get("csv_suffix", "") + extension
            with open(path, "w", newline="", encoding="utf-8") as csv_file:
                writer = csv.DictWriter(csv_file, fieldnames=[key for key, _ in columns], extrasaction="ignore")
                writer.writerow(dict(columns))
                writer.writerows(rows)
            print("CSV export written: {}".format(os.path.abspath(path)))
    if excel_path and combined:
        write_excel_export_sheets(excel_path, list(combined.values()))
        print("Excel export written: {}".format(os.path.abspath(excel_path)))


def _run_all_profiles(cmd):
    """Collect isolated scans, then print/export combined tables with tenancy."""
    writer = None
    if cmd.log_file:
        writer = MyWriter(sys.stdout, cmd.log_file)
        sys.stdout = writer
    try:
        return _collect_all_profiles(cmd)
    finally:
        if writer is not None:
            sys.stdout = writer.stdout
            writer.close()


def _collect_all_profiles(cmd):
    try:
        profiles, issues = unique_config_profiles(session_only=cmd.is_security_token)
    except (OSError, configparser.Error):
        print("ERROR: Cannot read OCI config profiles.")
        return 1
    for name, message in issues:
        print("Skipping profile '{}': {}".format(name, message))
    if not profiles:
        print("ERROR: No profiles with a unique tenancy and user were found.")
        return 1

    # Strip the selector and auth override; choose API/session auth per child.
    arguments = []
    skip_value = False
    for argument in _SCRIPT_ARGUMENTS[1:]:
        if skip_value:
            skip_value = False
        elif argument == "-cp":
            skip_value = True
        elif argument.startswith("-cp=") or argument == "-st":
            continue
        else:
            arguments.append(argument)

    failed, warnings, combined = [], [], {}
    csv_path = excel_path = ""
    with tempfile.TemporaryDirectory(prefix="oci-profiles-") as temporary:
        for index, (name, is_session) in enumerate(profiles, 1):
            print("Scanning profile {}/{}: {}".format(index, len(profiles), name), flush=True)
            child_env = dict(os.environ)
            child_env.pop("OCI_CLI_AUTH", None)
            report_path = os.path.join(temporary, "{}.json".format(index))
            child_env[_BATCH_REPORT_ENV] = report_path
            command = [sys.executable, _SCRIPT_ARGUMENTS[0]] + arguments + ["-cp=" + name]
            if is_session:
                command.append("-st")
            with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as diagnostics:
                try:
                    result = subprocess.run(command, env=child_env, stdout=diagnostics, stderr=subprocess.STDOUT)
                    status = result.returncode
                except OSError:
                    status = 1
                try:
                    with open(report_path, encoding="utf-8") as report_file:
                        report = json.load(report_file)
                    _merge_profile_report(combined, report)
                    csv_path = report["csv_export"]
                    excel_path = report["excel_export"]
                    warnings.extend((name, report["tenancy_name"], error) for error in report["errors"])
                except (OSError, ValueError, KeyError, TypeError):
                    status = status or 1
                    print("Profile '{}': no usable structured report returned.".format(name))
                if status:
                    failed.append(name)
                    print("Profile '{}' failed (exit {}). Continuing.".format(name, status), flush=True)
                    diagnostics.seek(0)
                    # Only failure diagnostics are shown; successful scans never
                    # print individual listings. Bound the diagnostic tail.
                    for line in deque(diagnostics, maxlen=15):
                        print("  " + line.rstrip())
    _write_combined_reports(combined, csv_path, excel_path)
    for name, tenancy_name, error in warnings:
        print("WARNING [{} / {}]: {}".format(name, tenancy_name, error))
    print("\nProfiles completed: {}; failed: {}; skipped with errors: {}".format(
        len(profiles) - len(failed), len(failed), len(issues)))
    return 1 if failed or issues or warnings else 0


class OCICompartments:
    """A compartment together with its full path (e.g. /root/prod/network) and depth level."""

    def __init__(self, details=None, fullpath="", level=0):
        self.details = details if details is not None else oci.identity.models.Compartment()
        self.fullpath = fullpath
        self.level = level

    def __repr__(self):
        return "OCICompartments(fullpath={!r}, level={}, id={!r})".format(
            self.fullpath, self.level, getattr(self.details, "id", None))


def _non_negative_int(value):
    parsed = int(value)
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be a non-negative integer")
    return parsed


def ensure_export_extension(path, extension):
    """Append .csv / .xlsx when the user omits the extension."""
    if not path.lower().endswith(extension.lower()):
        return path + extension
    return path


def resolve_export_paths(cmd, csv_default="", xlsx_default=""):
    """
    Turn argparse export flags into final paths on cmd (mutates cmd in place).

    After input_command_line(export_options=True), -csv / -excel with no path set
    csv_export / excel_export to _EXPORT_USE_DEFAULT; this applies script defaults.
    """
    if getattr(cmd, "csv_export", "") == _EXPORT_USE_DEFAULT:
        cmd.csv_export = csv_default
    elif getattr(cmd, "csv_export", ""):
        cmd.csv_export = ensure_export_extension(cmd.csv_export, ".csv")
    else:
        cmd.csv_export = ""

    if getattr(cmd, "excel_export", "") == _EXPORT_USE_DEFAULT:
        cmd.excel_export = xlsx_default
    elif getattr(cmd, "excel_export", ""):
        cmd.excel_export = ensure_export_extension(cmd.excel_export, ".xlsx")
    else:
        cmd.excel_export = ""

    return cmd


_LEADING_NUMBER_RE = re.compile(r"^(\d+(?:\.\d+)?)")


def _parse_excel_number(text, as_integer):
    """Parse a full number or a leading number (e.g. boot VPU '10 (auto)' -> 10)."""
    try:
        number = float(text)
    except (TypeError, ValueError):
        match = _LEADING_NUMBER_RE.match(text)
        if not match:
            return None
        number = float(match.group(1))
    if as_integer:
        return int(number)
    return number


def _excel_coerce_cell(column_key, value, int_columns, float_columns):
    """Return a value openpyxl can store as a number, or None/text for blanks."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and column_key in int_columns:
        return value
    if isinstance(value, float) and column_key in float_columns:
        return value

    text = str(value).strip()
    if text == "" or text == "-":
        return None

    if column_key in int_columns:
        parsed = _parse_excel_number(text, as_integer=True)
        if parsed is not None:
            return parsed
        return value
    if column_key in float_columns:
        parsed = _parse_excel_number(text, as_integer=False)
        if parsed is not None:
            return parsed
        return value
    return value


def write_excel_export_file(
    path,
    export_columns,
    rows,
    sheet_title="Export",
    int_columns=None,
    float_columns=None,
):
    """
    Write rows to an .xlsx file with numeric columns stored as Excel numbers.

    export_columns: list of (field_key, header_title) like EXPORT_COLUMNS in example scripts.
    rows: list of dicts keyed by field_key.
    int_columns / float_columns: sets of field_key names to coerce (blank and '-' become empty cells).
    """
    write_excel_export_sheets(path, [{
        "title": sheet_title,
        "export_columns": export_columns,
        "rows": rows,
        "int_columns": int_columns,
        "float_columns": float_columns,
    }])


def write_excel_export_sheets(path, sheets):
    """
    Write several sheets to one .xlsx file (same cell handling as write_excel_export_file).

    sheets: list of dicts with keys
      title          - sheet name (max 31 characters)
      export_columns - list of (field_key, header_title)
      rows           - list of dicts keyed by field_key
      int_columns / float_columns - optional sets of field_key names to store as numbers
    """
    try:
        from openpyxl import Workbook
    except ImportError:
        print("ERROR: Excel export requires openpyxl. Install with: pip install openpyxl")
        sys.exit(1)

    wb = Workbook()
    wb.remove(wb.active)
    for sheet in sheets:
        int_columns = sheet.get("int_columns") or frozenset()
        float_columns = sheet.get("float_columns") or frozenset()
        export_columns = sheet["export_columns"]
        field_keys = [key for key, _ in export_columns]

        ws = wb.create_sheet(title=(sheet.get("title") or "Export")[:31])
        ws.append([title for _, title in export_columns])
        for row in sheet["rows"]:
            ws.append([
                _excel_coerce_cell(key, row.get(key, ""), int_columns, float_columns)
                for key in field_keys
            ])
    wb.save(path)


def _add_export_arguments(parser):
    parser.add_argument(
        "-csv",
        "--csv",
        nargs="?",
        const=_EXPORT_USE_DEFAULT,
        default="",
        dest="csv_export",
        metavar="FILE",
        help="Write tabular results to CSV (optional FILE; script default name if omitted)",
    )
    parser.add_argument(
        "-excel",
        "--excel",
        "-xlsx",
        "--xlsx",
        nargs="?",
        const=_EXPORT_USE_DEFAULT,
        default="",
        dest="excel_export",
        metavar="FILE",
        help="Write tabular results to Excel .xlsx (optional FILE; requires openpyxl)",
    )


##########################################################################
# input_command_line
##########################################################################
def input_command_line(help=False, export_options=False, min_age_option=False, disable_imds_v1_option=False, vcn_option=False, multi_profile_option=False,
                       extra_arguments=None):
    """Parse the standard framework CLI and return an argparse.Namespace.

    The *_option flags enable optional arguments shared by several scripts.
    extra_arguments(parser) can register script-specific arguments so they
    appear in -h. With multi_profile_option, -cp all runs the batch and exits.
    """
    parser = argparse.ArgumentParser(formatter_class=lambda prog: argparse.HelpFormatter(prog, max_help_position=80, width=130))
    profile_help = 'Config Profile inside the config file'
    if multi_profile_option:
        profile_help += '; all runs once per unique tenancy + user'
    parser.add_argument('-cp', default="DEFAULT", dest='config_profile', help=profile_help)
    parser.add_argument('-ip', action='store_true', default=False, dest='is_instance_principals', help='Use Instance Principals for Authentication')
    parser.add_argument('-dt', action='store_true', default=False, dest='is_delegation_token', help='Use Delegation Token for Authentication')
    parser.add_argument('-st', action='store_true', default=False, dest='is_security_token', help='Use Session (Security Token) Authentication, created with "oci session authenticate"')
    parser.add_argument('-i', '--interactive', nargs='?', const=DefaultSessionProfile, default="", dest='interactive_profile', metavar='PROFILE',
                        help='Interactive browser login: create or reuse a session token via the OCI CLI ("oci session authenticate"). Optional session profile name, default: {}'.format(DefaultSessionProfile))
    parser.add_argument("-log", nargs='?', const='log.txt', default="", dest='log_file', help="Output also to logfile. If logfile not specified, will log to log.txt")
    parser.add_argument("-rg", default="", dest='region', help="Select Region")
    parser.add_argument("-c", default="", dest='compartment', help="Select Compartment (OCID, name or full path e.g. /root/prod)")
    if export_options:
        _add_export_arguments(parser)
    if min_age_option:
        parser.add_argument(
            "-minage",
            "--minage",
            type=_non_negative_int,
            default=0,
            dest="min_age_days",
            metavar="DAYS",
            help="Only include resources at least DAYS old (from time_created)",
        )
    if disable_imds_v1_option:
        parser.add_argument(
            "-disable",
            "--disable",
            action="store_true",
            default=False,
            dest="disable_imds_v1",
            help="Disable IMDS v1 on matching instances (requires manage instance permission)",
        )
    if vcn_option:
        parser.add_argument(
            "-vcn",
            "--vcn",
            default="",
            dest="vcn",
            metavar="VCN",
            help="Select VCN (OCID or display name; use -c / -rg to narrow a name search)",
        )
    if extra_arguments is not None:
        extra_arguments(parser)
    cmd = parser.parse_args()

    if cmd.config_profile.lower() == "all":
        if not multi_profile_option:
            parser.error("-cp all is not supported by this script; select one profile")
        if (cmd.is_instance_principals or cmd.is_delegation_token or cmd.interactive_profile
                or os.environ.get("OCI_CLI_CLOUD_SHELL", "").lower() == "true"):
            parser.error("-cp all uses config profiles and cannot be combined with instance/delegation principals, Cloud Shell or interactive login")
        if getattr(cmd, "disable_imds_v1", False):
            parser.error("-cp all supports IMDS inventory only; use one profile with -disable")
        if help:
            parser.print_help()
            return cmd
        sys.exit(_run_all_profiles(cmd))

    if os.environ.get(_BATCH_REPORT_ENV):
        cmd.log_file = ""  # The batch parent writes the combined log.

    # If running in Cloud Shell (OCI_CLI_CLOUD_SHELL=true), default to Delegation Token
    if os.environ.get("OCI_CLI_CLOUD_SHELL", "").lower() == "true":
        print("Running in Cloud Shell..")
        cmd.is_delegation_token = True
        cmd.is_instance_principals = False
        cmd.is_security_token = False
        cmd.interactive_profile = ""
        cmd.config_profile = "DEFAULT"

    # Interactive browser login: session token authentication using the chosen session profile
    elif cmd.interactive_profile:
        cmd.is_security_token = True
        cmd.is_instance_principals = False
        cmd.is_delegation_token = False
        cmd.config_profile = cmd.interactive_profile

    # If OCI_CLI_AUTH=security_token is set (same variable the OCI CLI uses), default to Session Authentication
    elif os.environ.get("OCI_CLI_AUTH", "").lower() == "security_token" and not (cmd.is_instance_principals or cmd.is_delegation_token):
        cmd.is_security_token = True

    if help:
        parser.print_help()

    return cmd


##########################################################################
# Create signer for Authentication
# Input - config_profile, is_instance_principals, is_delegation_token, is_security_token
#         interactive: create/reuse the session token via the OCI CLI before using it (implies is_security_token)
#         region: region to create the interactive session in (optional, CLI prompts if empty)
# Output - config and signer objects
##########################################################################
def create_signer(config_profile, is_instance_principals, is_delegation_token, is_security_token=False, interactive=False, region=""):

    if interactive:
        is_security_token = True
        ensure_interactive_session(config_profile, region)

    # -----------------------------
    # Instance Principals
    # -----------------------------
    if is_instance_principals:
        try:
            signer = oci.auth.signers.InstancePrincipalsSecurityTokenSigner()
            config = {'region': signer.region, 'tenancy': signer.tenancy_id}
            return config, signer

        except Exception as e:
            print("Error obtaining instance principals certificate, aborting: {}".format(e))
            sys.exit(1)

    # -----------------------------
    # Delegation Token (OCI Cloud Shell)
    # -----------------------------
    elif is_delegation_token:

        try:
            # check if env variables OCI_CONFIG_FILE, OCI_CONFIG_PROFILE exist and use them
            env_config_file = os.environ.get('OCI_CONFIG_FILE')
            env_config_section = os.environ.get('OCI_CONFIG_PROFILE')

            if env_config_file is None or env_config_section is None:
                print("*** OCI_CONFIG_FILE and OCI_CONFIG_PROFILE env variables not found, abort. ***")
                print("")
                sys.exit(1)

            config = oci.config.from_file(env_config_file, env_config_section)
            delegation_token_location = config["delegation_token_file"]

            with open(delegation_token_location, 'r') as delegation_token_file:
                delegation_token = delegation_token_file.read().strip()

            # get signer from delegation token
            signer = oci.auth.signers.InstancePrincipalsDelegationTokenSigner(delegation_token=delegation_token)
            return config, signer

        except KeyError:
            print("* Key Error obtaining delegation_token_file from config profile, aborting")
            sys.exit(1)

        except Exception as e:
            print("Error obtaining delegation token authentication, aborting: {}".format(e))
            sys.exit(1)

    # -----------------------------
    # Session / Security Token authentication
    # Profile created with: oci session authenticate [--profile-name NAME]
    # The profile contains security_token_file, key_file, tenancy and region (no user/fingerprint).
    # https://docs.oracle.com/en-us/iaas/Content/API/SDKDocs/clitoken.htm
    # -----------------------------
    elif is_security_token:
        try:
            config = oci.config.from_file(
                oci.config.DEFAULT_LOCATION,
                (config_profile if config_profile else oci.config.DEFAULT_PROFILE)
            )
            token_file = config["security_token_file"]
            with open(os.path.expanduser(token_file), 'r') as f:
                token = f.read().strip()

            private_key = oci.signer.load_private_key_from_file(
                config["key_file"],
                pass_phrase=oci.config.get_config_value_or_default(config, "pass_phrase")
            )

            # Check the token has not expired before making any API call
            token_container = oci.auth.security_token_container.SecurityTokenContainer(None, token)
            if not token_container.valid():
                print("The session token in profile '{}' has expired.".format(config_profile))
                print("Refresh it with:  oci session refresh --profile {}".format(config_profile))
                print("or re-authenticate: oci session authenticate --profile-name {}".format(config_profile))
                sys.exit(1)

            # Token identity takes precedence over any inherited DEFAULT user.
            if token_container.get_jwt().get("sub"):
                config["user"] = token_container.get_jwt()["sub"]

            signer = oci.auth.signers.SecurityTokenSigner(token, private_key)
            return config, signer

        except KeyError as e:
            print("Profile '{}' is missing key {} - is this a session profile created with 'oci session authenticate'? aborting".format(config_profile, e))
            sys.exit(1)

        except Exception as e:
            print("Error obtaining session token authentication, aborting: {}".format(e))
            sys.exit(1)

    # -----------------------------
    # config file authentication (~/.oci/config)
    # -----------------------------
    else:
        try:
            config = oci.config.from_file(
                oci.config.DEFAULT_LOCATION,
                (config_profile if config_profile else oci.config.DEFAULT_PROFILE)
            )
            oci.config.validate_config(config)
            signer = oci.signer.Signer(
                tenancy=config["tenancy"],
                user=config["user"],
                fingerprint=config["fingerprint"],
                private_key_file_location=config.get("key_file"),
                pass_phrase=oci.config.get_config_value_or_default(config, "pass_phrase"),
                private_key_content=config.get("key_content")
            )
        except Exception as e:
            print("Error obtaining authentication, did you configure the config file? aborting: {}".format(e))
            sys.exit(1)

        return config, signer


#################################################
# Session profile helpers (interactive browser login)
#################################################
def session_profile_status(profile):
    """
    Inspect a profile in ~/.oci/config.
    Returns (status, expiry) where status is one of:
      "missing"     - profile does not exist
      "not_session" - profile exists but is a regular API key profile (no security_token_file)
      "expired"     - session profile whose token has expired (or token file is unreadable)
      "valid"       - session profile with a valid token
    expiry is a datetime (local time) for session profiles, else None.
    """
    try:
        config = oci.config.from_file(oci.config.DEFAULT_LOCATION, profile)
    except (oci.exceptions.ConfigFileNotFound, oci.exceptions.ProfileNotFound):
        return "missing", None

    if "security_token_file" not in config:
        return "not_session", None

    try:
        with open(os.path.expanduser(config["security_token_file"]), 'r') as f:
            token = f.read().strip()
        container = oci.auth.security_token_container.SecurityTokenContainer(None, token)
        expiry = datetime.fromtimestamp(container.get_jwt()["exp"])
        return ("valid" if container.valid() else "expired"), expiry
    except Exception:
        return "expired", None


def ensure_interactive_session(profile, region=""):
    """
    Make sure a valid session token exists for `profile`, using the OCI CLI:
      - reuse it if still valid
      - try 'oci session refresh' if expired (works up to 24h after login)
      - otherwise run 'oci session authenticate' (opens a browser for login)
    Refuses to touch a profile that is not a session profile. Exits on failure.
    """
    oci_cli = shutil.which("oci")
    if oci_cli is None:
        print("Interactive login requires the OCI CLI ('oci' not found in PATH).")
        print("Install it: https://docs.oracle.com/en-us/iaas/Content/API/SDKDocs/cliinstall.htm  (or: pip install oci-cli)")
        sys.exit(1)

    status, expiry = session_profile_status(profile)

    if status == "not_session":
        print("Profile '{}' exists in {} but is not a session profile - refusing to overwrite it.".format(profile, oci.config.DEFAULT_LOCATION))
        print("Choose another session profile name, e.g.:  --interactive MYSESSION")
        sys.exit(1)

    if status == "valid":
        print("Reusing session profile '{}' (token valid until {:%Y-%m-%d %H:%M:%S})".format(profile, expiry))
        return

    if status == "expired":
        print("Session profile '{}' has expired, trying to refresh..".format(profile))
        result = subprocess.run([oci_cli, "session", "refresh", "--profile", profile])
        status, expiry = session_profile_status(profile)
        if result.returncode == 0 and status == "valid":
            print("Session refreshed (token valid until {:%Y-%m-%d %H:%M:%S})".format(expiry))
            return
        print("Refresh not possible, a new browser login is required.")

    print("Starting browser login for session profile '{}'..".format(profile))
    command = [oci_cli, "session", "authenticate", "--profile-name", profile]
    if region:
        command += ["--region", region]
    result = subprocess.run(command)
    if result.returncode != 0:
        print("'oci session authenticate' failed (exit code {}), aborting".format(result.returncode))
        sys.exit(1)

    status, expiry = session_profile_status(profile)
    if status != "valid":
        print("Session profile '{}' is still not usable after login (status: {}), aborting".format(profile, status))
        sys.exit(1)
    print("Session created (token valid until {:%Y-%m-%d %H:%M:%S})".format(expiry))


#################################################
#                 Login
#################################################
def login(config, signer):
    """Print SDK version and the identity we are connected with. Returns the user name (or None if unknown)."""
    print("OCI SDK Version: {}".format(oci.__version__))

    # Instance Principals / Delegation Token have no user (session auth gets it from the token in create_signer)
    user_id = config.get("user")
    if user_id is None:
        print("Logged in as: {} @ {}".format("Instance Principal / Delegation Token", config["region"]))
        return None

    identity = oci.identity.IdentityClient(config, signer=signer)
    try:
        user = identity.get_user(user_id=user_id).data
        print("Logged in as: {} @ {}".format(user.name, config["region"]))
        return user.name
    except oci.exceptions.ServiceError as e:
        print("Logged in as: {} @ {} (could not read user: {})".format(user_id, config["region"], e.message))
        return None


#################################################
#              GetHomeRegion
#################################################
def GetHomeRegion(config, signer):
    home_region = ""
    identity = oci.identity.IdentityClient(config, signer=signer)
    regionDetails = identity.list_region_subscriptions(tenancy_id=config["tenancy"]).data

    # Set home region for connection
    for reg in regionDetails:
        if reg.is_home_region:
            home_region = str(reg.region_name)

    return home_region


#################################################
#              GetTenantName
#################################################
def GetTenantName(config, signer):
    identity = oci.identity.IdentityClient(config, signer=signer)
    tenancy = identity.get_tenancy(config['tenancy']).data
    return tenancy.name


#################################################
#              SubscribedRegions
#################################################
def SubscribedRegions(config, signer):
    regions = []
    identity = oci.identity.IdentityClient(config, signer=signer)
    regionDetails = identity.list_region_subscriptions(tenancy_id=config["tenancy"]).data

    # Add subscribed regions to list
    for detail in regionDetails:
        regions.append(detail.region_name)

    return regions


#################################################
# Basic Get Compartments Function
# subtree=True is only valid when rootID is the tenancy OCID and
# returns the whole compartment hierarchy in a single (paginated) call.
#################################################
def GetCompartments(identity, rootID, subtree=False):
    for attempt in range(MaxRetries):
        try:
            compartments = oci.pagination.list_call_get_all_results(
                identity.list_compartments,
                compartment_id=rootID,
                compartment_id_in_subtree=subtree,
                access_level="ANY",
                retry_strategy=oci.retry.DEFAULT_RETRY_STRATEGY
            ).data
            return compartments
        except oci.exceptions.ServiceError as e:
            if e.status == 429:
                print("API busy.. retry {}/{}".format(attempt + 1, MaxRetries), end="\r")
                time.sleep(WaitRefresh)
            else:
                print("Error listing compartments for {}: {}".format(rootID, e.message))
                return []
    print("Giving up listing compartments for {} after {} retries".format(rootID, MaxRetries))
    return []


#################################################
# Get compartments for the tenant
# Returns a list of OCICompartments (root first, then sorted by full path)
# containing only ACTIVE compartments whose parents are also ACTIVE/accessible.
#################################################
def GetFullCompartments(config, signer):
    identity = oci.identity.IdentityClient(config, signer=signer)
    tenancy_id = config["tenancy"]

    # Synthetic root compartment entry
    root = oci.identity.models.Compartment()
    root.id = tenancy_id
    root.name = "root compartment"
    root.lifecycle_state = "ACTIVE"
    root.compartment_id = None

    result = [OCICompartments(root, "/root", 0)]

    # One call for the whole hierarchy instead of one call per compartment
    all_compartments = GetCompartments(identity, tenancy_id, subtree=True)
    active = {comp.id: comp for comp in all_compartments if comp.lifecycle_state == "ACTIVE"}

    # Resolve each compartment's path by walking up to the root (depth is at most 6)
    paths = {tenancy_id: ("/root", 0)}

    def resolve(compartment_id):
        if compartment_id in paths:
            return paths[compartment_id]
        comp = active.get(compartment_id)
        if comp is None:
            # parent is deleted or not accessible to this identity
            return None
        parent = resolve(comp.compartment_id)
        if parent is None:
            return None
        path = (parent[0] + "/" + comp.name, parent[1] + 1)
        paths[compartment_id] = path
        return path

    for compartment_id, comp in active.items():
        resolved = resolve(compartment_id)
        if resolved is not None:
            result.append(OCICompartments(comp, resolved[0], resolved[1]))

    # Sort hierarchically by path components, root stays first
    result.sort(key=lambda c: c.fullpath.split("/"))
    return result


#################################################
# Resolve Compartment OCID to Full Path using the full list of compartments
#################################################
def GetCompartmentFullPath(compartments, ocid):
    """
    Given a list of OCICompartments objects and an OCID,
    returns the full path of the compartment that matches the given OCID.
    If not found, returns None.
    """
    for compartment in compartments:
        if hasattr(compartment, "details") and getattr(compartment.details, "id", None) == ocid:
            return getattr(compartment, "fullpath", None)
    return None


#################################################
# Find a compartment by OCID, name or full path
#################################################
def _owner_tag_keys_from_config_dict(config):
    if not config:
        return None
    keys = ("owner_namespace", "owner_name", "owner_created")
    mapping = {key: str(config.get(key) or "").strip() for key in keys}
    return mapping if all(mapping.values()) else None


def _owner_tag_keys_from_environment():
    """Optional defaults for Cloud Shell/principals without a custom OCI profile."""
    return _owner_tag_keys_from_config_dict({
        "owner_namespace": os.environ.get("OCI_OWNER_NAMESPACE"),
        "owner_name": os.environ.get("OCI_OWNER_NAME"),
        "owner_created": os.environ.get("OCI_OWNER_CREATED"),
    })


def _owner_tag_keys_from_config_file(config_profile=None):
    config_path = _config_file_path()
    profile = config_profile or oci.config.DEFAULT_PROFILE
    if not os.path.isfile(config_path):
        return None

    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read(config_path, encoding="utf-8")
    except (OSError, configparser.Error):
        return None
    if profile not in parser:
        return None
    return _owner_tag_keys_from_config_dict(parser[profile])


def _warn_owner_tag_config_missing():
    global _get_owner_config_warning_shown
    if _get_owner_config_warning_shown:
        return
    _get_owner_config_warning_shown = True
    print("WARNING: get_owner: owner tag mapping is not configured; owner metadata is unavailable.")
    print("Set all three environment variables (example names; use your tenancy's actual tags):")
    print('  export OCI_OWNER_NAMESPACE="Mandatory_Tags"')
    print('  export OCI_OWNER_NAME="Owner"')
    print('  export OCI_OWNER_CREATED="CreatedOn"')
    print("Or set owner_namespace, owner_name and owner_created in your OCI config profile.")


def get_owner(defined_tags, config=None, config_profile=None):
    """
    Read owner and created-on values from predefined (defined) tags on a resource.

    Tag key names and namespace are resolved from the supplied config dict, then
    the selected OCI config profile, then the environment. The environment is a
    fallback for Cloud Shell and principals; per-profile mappings take priority.
    Each source must provide all three values (sources are not mixed):
      owner_namespace  - defined-tags namespace (e.g. Mandatory_Tags)
      owner_name       - tag key for owner (e.g. Owner)
      owner_created    - tag key for created date (e.g. CreatedOn)

    Environment equivalents: OCI_OWNER_NAMESPACE, OCI_OWNER_NAME, OCI_OWNER_CREATED.

    Parameters
    ----------
    defined_tags : dict
        Resource defined_tags as returned by OCI APIs (namespace -> {key: value}).
    config : dict, optional
        Config dict from create_signer(); owner_* keys are used when present.
    config_profile : str, optional
        Profile in ~/.oci/config when owner_* keys are not in `config` (default: DEFAULT).

    Returns
    -------
    dict
        {'owner': str or None, 'created_on': str or None}
    """
    mapping = _owner_tag_keys_from_config_dict(config)
    if mapping is None:
        mapping = _owner_tag_keys_from_config_file(config_profile)
    if mapping is None:
        mapping = _owner_tag_keys_from_environment()

    if mapping is None:
        _warn_owner_tag_config_missing()
        return {"owner": None, "created_on": None}

    defined_tags = defined_tags or {}
    ns_tags = defined_tags.get(mapping["owner_namespace"]) or {}

    return {
        "owner": ns_tags.get(mapping["owner_name"]),
        "created_on": ns_tags.get(mapping["owner_created"]),
    }


def FindCompartment(compartments, value):
    """
    Given a list of OCICompartments objects and a value that is either an OCID,
    a full path (e.g. /root/prod/network) or a compartment name,
    returns the first matching OCICompartments object or None.
    """
    for compartment in compartments:
        if compartment.details.id == value or compartment.fullpath == value:
            return compartment
    for compartment in compartments:
        if compartment.details.name == value:
            return compartment
    return None


def compartments_to_scan(compartments, selected_compartment_id):
    """Return the -c subtree (selected compartment and descendants), or all compartments."""
    if not selected_compartment_id:
        return compartments
    path_by_id = {c.details.id: c.fullpath for c in compartments}
    selected_path = path_by_id.get(selected_compartment_id)
    return [
        c for c in compartments
        if c.details.id == selected_compartment_id
        or (selected_path and (c.fullpath == selected_path or c.fullpath.startswith(selected_path + "/")))
    ]


##########################################################################
# Checking SDK Version
# Minimum version requirements for OCI SDK
##########################################################################
def check_oci_version(min_oci_version_required):
    outdated = False

    for i, rl in zip(oci.__version__.split("."), min_oci_version_required.split(".")):
        if int(i) > int(rl):
            break
        if int(i) < int(rl):
            outdated = True
            break

    if outdated:
        print("Your version of the OCI SDK is out-of-date. Please first upgrade your OCI SDK Library by running the command:")
        print("OCI SDK Version : {}".format(oci.__version__))
        print("Min SDK required: {}".format(min_oci_version_required))
        print("pip install --upgrade oci")
        sys.exit(1)


#############################################
# MyWriter to redirect output
#############################################
def CurrentTimeString():
    return time.strftime("%D %H:%M:%S", time.localtime())


class MyWriter:
    """
    Tee-style writer: everything written to it goes to the original stdout
    and is appended to a log file. Install with `sys.stdout = MyWriter(sys.stdout, "log.txt")`.
    """

    def __init__(self, stdout, filename):
        self.stdout = stdout
        self.filename = filename
        self.logfile = open(self.filename, "a", encoding="utf-8")

    def write(self, text):
        self.stdout.write(text)
        self.logfile.write(text)

    def flush(self):
        self.stdout.flush()
        self.logfile.flush()

    def close(self):
        # Only close the log file - never the real stdout
        self.flush()
        self.logfile.close()

    def isatty(self):
        return self.stdout.isatty()

    def __getattr__(self, name):
        # Delegate anything else (encoding, fileno, ...) to the real stdout
        return getattr(self.stdout, name)
