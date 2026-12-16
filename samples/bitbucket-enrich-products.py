#!/usr/bin/env python3
"""
enrich_api_products.py

Walks through a folder of cloned API repositories, finds the single
"API product" YAML file in each repository (identified by its first
line, which must start with "product:"), and enriches it with data
from a CSV file:

    - x-bec-information.classification            <- CSV "classification (filled out by DAs)"
    - x-bec-information.factory-name               <- CSV "factory-name-ABACUS"
    - x-bec-information.data-sharing-declaration    <- CSV "LINK to data-sharing-declaration"
    - info.categories (list, appended)              <- CSV "BoaP categorization (filled out by DAs)"

Matching between CSV and product file is done on:
    CSV column "product-name"  ==  product file's info.name

Rules:
    - A field is only touched if the CSV has a non-empty value for it.
    - Existing values in the product file ARE overwritten by the CSV
      value (git will show "no change" for identical lines).
    - Categories are only ADDED (never removed); duplicates are skipped.
    - The key order of the YAML file is preserved. New keys (e.g. a
      missing x-bec-information block, or a brand new field inside it)
      are appended at the end of their parent mapping - that's the only
      case where "order" is not fully preserved, because the key didn't
      exist before.

Usage:
    python bitbucket-enrich-products.py --api-folder <folder> --csv <csv-file> [--test] [--api-name <name>]
    python bitbucket-enrich-products.py --api-folder <folder> --publish [--api-name <name>]
    python bitbucket-enrich-products.py --api-folder <folder> --create-pull-requests \
        --branch-name <branch> --commit-message <msg> [--clean-branch] [--test] [--api-name <name>]
    python bitbucket-enrich-products.py --api-folder <folder> --retry-log <publish-log-file> [--api-name <name>]
    python bitbucket-enrich-products.py --api-folder <folder> --fix-llm-string-fuckup \
        [--commit-message <msg>] [--test] [--api-name <name>]

Example:
    shell/clone-project.sh API-CONTRACTS /tmp/api-contracts develop
    python py/bitbucket-enrich-products.py --api-folder /tmp/api-contracts/ --csv api-classifications.csv --test
    python py/bitbucket-enrich-products.py --api-folder /tmp/api-contracts/ --publish --api-name sor-v1
    python py/bitbucket-enrich-products.py --api-folder /tmp/api-contracts/ --retry-log bitbucket-enrichment-publish-20260930-213025.log
    python py/bitbucket-enrich-products.py --api-folder /tmp/api-contracts/ --create-pull-requests --branch-name "feature/APK-8332-documentation-quality" --commit-message "Pull request with classification and category updates based on EA and DA input" --test
    python py/bitbucket-enrich-products.py --api-folder /tmp/api-contracts/ --fix-llm-string-fuckup --test
    python py/bitbucket-enrich-products.py --api-folder /tmp/api-contracts/ --fix-llm-string-fuckup --api-name e-boks-v1
    
Notes:
    - CSV can be ';' or ',' delimited - this is auto-detected.
    - One repository = one subfolder directly under --api-folder.
    - --api-name refers to the folder name of the repository (not the
      product name / info.name inside the file).
    - This script never talks to Bitbucket; use shell/clone-project.sh
      beforehand to (re-)clone --api-folder's repositories.
    - --publish is standalone: it does not read the CSV or enrich, it only
      uploads YAML files to the publish server, once per organisation
      ('web'/'bank') listed in that repository's publish.jenkins file. It
      only publishes repositories whose product file this tool changed
      (modified in the git working tree); unchanged repositories are skipped.
    - --create-pull-requests is standalone: it takes the product-file
      changes this tool already wrote into each cloned repository, puts
      them on a new branch (--branch-name), pushes it and opens a Bitbucket
      pull request against 'develop'. It prompts for a username/password.
    - --retry-log re-publishes only the (repository, organisation) pairs
      that failed in a previous publish log, regardless of git state.
    - --fix-llm-string-fuckup repairs product files whose long string values
      an earlier enrichment run folded across several lines (PyYAML's default
      line-wrapping). It re-emits the product file with wrapping disabled so
      the strings are single lines again, preserving any real enrichment
      changes, then commits on the CURRENT branch and pushes to 'origin'. It
      only touches product files that differ from 'develop' and contain at
      least one pure line-wrap change; it prompts for a username/password.
"""

import argparse
import collections
import csv
import getpass
import io
import os
import re
import stat
import subprocess
import sys
import tempfile
from datetime import datetime
from urllib.parse import quote

import requests
import urllib3
import yaml

# The publish server uses a self-signed/internal cert (curl -k / --insecure),
# so suppress the resulting InsecureRequestWarning noise on every call.
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

PUBLISH_URL = "https://api-migration-api-coe-d1.apps.c04t.paas.ocp.bec.dk/publish"
PUBLISH_JENKINS_FILENAME = "publish.jenkins"
PUBLISH_BUILD_NAME = "enrichment"
PUBLISH_ENVIRONMENT_NAME = "dev"
# Matches e.g. verifyAndPublishAPI( "web" ) / verifyAndPublishAPI("bank") in publish.jenkins
PUBLISH_ORG_PATTERN = re.compile(r'verifyAndPublishAPI\s*\(\s*["\']([^"\']+)["\']\s*\)')

# Bitbucket Data Center server and the branch pull requests target.
BITBUCKET_SERVER = "bitbucket.intra.bec.dk"
PR_TARGET_BRANCH = "develop"

# --fix-llm-string-fuckup: branch the corruption is compared against, the
# commit message used, and a very large yaml.dump width so no scalar gets
# folded across lines (that folding is exactly what we're undoing).
FIX_BASE_BRANCH = "develop"
FIX_DEFAULT_COMMIT_MESSAGE = "Fix product file string line-wrapping introduced by enrichment tool"
FIX_DUMP_WIDTH = 1_000_000


# --- CSV column names (exact headers as provided) --------------------------
COL_PRODUCT_NAME = "product-name"
COL_CLASSIFICATION = "classification (filled out by DAs)"
COL_CATEGORY = "BoaP categorization (filled out by DAs)"
COL_FACTORY = "factory-name-ABACUS"
COL_LINK = "LINK to data-sharing-declaration"

PRODUCT_FILE_FIRST_LINE_PREFIX = "product:"

# Allowed values - anything else found in the CSV is reported as a mismatch
# in the run summary but is still applied to the product file as-is.
ALLOWED_CLASSIFICATIONS = [
    "Factory",
    "Regulatory",
    "Factory Internal",
    "System",
    "Technical",
    "Vendor",
    "Platform",
]

ALLOWED_CATEGORIES = [
    "Customer Channel Management",
    "Customer Advisory",
    "Sales Management",
    "Marketing Management",
    "Party Management",
    "Deposit Management",
    "Loan & Credit Management",
    "Payment Management",
    "Pension Management",
    "Trade Finance Management",
    "Investment Management",
    "Trade Management",
    "Custody Management",
    "Collateral Management",
    "Card management",
    "Corporate Treasury Management",
    "Partnership Management",
    "Product Management",
    "Work Management",
    "Agreement Management",
    "Document Management",
    "Regulatory Reporting",
    "Finance Management",
    "Finance Data Management",
    "BI & Analytics",
    "Security Management",
    "Audit Management",
    "Data Management",
    "Enterprise Management",
    "Liquidity Risk Management",
    "Credit Risk Management",
    "Market Risk Management",
    "Operational Risk",
    "Financial Crime Risk Management",
]

# Case-insensitive lookup to the canonically-cased allowed value, e.g.
# "factory internal" -> "Factory Internal".
ALLOWED_CLASSIFICATIONS_LOOKUP = {v.lower(): v for v in ALLOWED_CLASSIFICATIONS}
ALLOWED_CATEGORIES_LOOKUP = {v.lower(): v for v in ALLOWED_CATEGORIES}

# Encodings to try, in order, when reading a text file. "latin-1" (aka
# iso-8859-1) maps every byte 0-255 to a codepoint, so it never raises a
# UnicodeDecodeError - it's the guaranteed-to-succeed last resort. cp1252
# (Windows-1252) is tried before it because it's the far more common
# real-world encoding for files coming off Windows machines/Excel exports,
# and is a superset of latin-1 for the printable range.
ENCODINGS_TO_TRY = ("utf-8-sig", "utf-8", "cp1252", "latin-1")


def read_text_file(path):
    """
    Read a text file, trying several encodings in turn.
    Returns (text, encoding_used). Never raises UnicodeDecodeError,
    since "latin-1" as the last resort always succeeds.
    """
    last_err = None
    for encoding in ENCODINGS_TO_TRY:
        try:
            with open(path, "r", encoding=encoding, newline="") as f:
                return f.read(), encoding
        except (UnicodeDecodeError, UnicodeError) as e:
            last_err = e
            continue
    # Should be unreachable (latin-1 always succeeds), but just in case.
    raise last_err


def detect_delimiter(sample_text):
    """Detect whether the CSV uses ';' or ',' as delimiter."""
    try:
        dialect = csv.Sniffer().sniff(sample_text, delimiters=";,")
        return dialect.delimiter
    except csv.Error:
        first_line = sample_text.splitlines()[0] if sample_text else ""
        return ";" if first_line.count(";") >= first_line.count(",") else ","


def normalize_allowed_value(value, lookup):
    """Return the canonically-cased allowed value for a case-insensitive match, else the value unchanged."""
    return lookup.get(value.lower(), value)


def read_csv(csv_path):
    """
    Read the CSV file and aggregate rows by product-name.

    Returns (data, line_count):
        data = {
            product_name: {
                "classification": <str or "">,
                "factory_name": <str or "">,
                "link": <str or "">,
                "categories": [<str>, ...],   # in order, deduplicated
            },
            ...
        }
        line_count = total number of lines in the CSV file (incl. header)
    """
    text, encoding = read_text_file(csv_path)
    if encoding not in ("utf-8-sig", "utf-8"):
        print(f"Note: CSV file is not UTF-8, read it using '{encoding}' encoding instead.")

    line_count = len(text.splitlines())

    sample = text[:4096]
    delimiter = detect_delimiter(sample)

    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    if reader.fieldnames:
        reader.fieldnames = [h.strip() for h in reader.fieldnames]

    required = [COL_PRODUCT_NAME, COL_CLASSIFICATION, COL_CATEGORY, COL_FACTORY, COL_LINK]
    missing = [c for c in required if c not in (reader.fieldnames or [])]
    if missing:
        print("ERROR: CSV is missing expected column(s):")
        for m in missing:
            print(f"  - {m}")
        print(f"Columns found: {reader.fieldnames}")
        sys.exit(1)

    data = {}
    for row in reader:
        product_name = (row.get(COL_PRODUCT_NAME) or "").strip()
        if not product_name:
            continue

        classification = (row.get(COL_CLASSIFICATION) or "").strip()
        factory_name = (row.get(COL_FACTORY) or "").strip()
        link = (row.get(COL_LINK) or "").strip()
        category = (row.get(COL_CATEGORY) or "").strip()

        if classification:
            classification = normalize_allowed_value(classification, ALLOWED_CLASSIFICATIONS_LOOKUP)
        if category:
            category = normalize_allowed_value(category, ALLOWED_CATEGORIES_LOOKUP)

        entry = data.setdefault(
            product_name,
            {"classification": "", "factory_name": "", "link": "", "categories": []},
        )

        # Last non-empty value wins for single-value fields.
        if classification:
            entry["classification"] = classification
        if factory_name:
            entry["factory_name"] = factory_name
        if link:
            entry["link"] = link
        if category and category not in entry["categories"]:
            entry["categories"].append(category)

    return data, line_count


def find_invalid_values(repo_name, product_name, csv_entry):
    """
    Check csv_entry's classification and categories against the allowed
    lists. Returns a list of (repo_name, product_name, field, value) tuples
    for anything that doesn't match - the values are still applied to the
    product file, this is only used for reporting in the run summary.
    """
    invalid = []

    classification = csv_entry["classification"]
    if classification and classification not in ALLOWED_CLASSIFICATIONS:
        invalid.append((repo_name, product_name, "classification", classification))

    for category in csv_entry["categories"]:
        if category not in ALLOWED_CATEGORIES:
            invalid.append((repo_name, product_name, "category", category))

    return invalid


def find_product_file(repo_path):
    """
    Find the API product file directly inside repo_path: the file whose
    first line starts with "product:". Returns the full path, or None.
    """
    try:
        entries = sorted(os.listdir(repo_path))
    except OSError:
        return None

    for entry in entries:
        full_path = os.path.join(repo_path, entry)
        if not os.path.isfile(full_path):
            continue
        try:
            text, _ = read_text_file(full_path)
        except OSError:
            continue

        first_line = text.splitlines()[0].strip() if text else ""
        if first_line.startswith(PRODUCT_FILE_FIRST_LINE_PREFIX):
            return full_path

    return None


def find_publish_organisations(repo_path):
    """
    Read repo_path's publish.jenkins and return the organisation-name
    values to publish to (e.g. ["api-web", "api-bank"]), in file order,
    deduplicated. Returns None if publish.jenkins doesn't exist.
    """
    jenkins_file = os.path.join(repo_path, PUBLISH_JENKINS_FILENAME)
    if not os.path.isfile(jenkins_file):
        return None

    text, _ = read_text_file(jenkins_file)

    organisations = []
    for match in PUBLISH_ORG_PATTERN.finditer(text):
        organisation = f"api-{match.group(1)}"
        if organisation not in organisations:
            organisations.append(organisation)

    return organisations


def find_yaml_files(repo_path):
    """Return all *.yaml/*.yml files directly inside repo_path, sorted."""
    try:
        entries = sorted(os.listdir(repo_path))
    except OSError:
        return []

    return [
        os.path.join(repo_path, entry)
        for entry in entries
        if os.path.isfile(os.path.join(repo_path, entry)) and entry.lower().endswith((".yaml", ".yml"))
    ]


def publish_to_organisation(yaml_files, organisation):
    """
    POST yaml_files to PUBLISH_URL for one organisation, mirroring:
        curl -sSk -F "<name>.yaml=@<name>.yaml" ... -F "build-name=..."
             -F "organisation-name=..." -F "environment-name=..." <url>

    Returns (ok, status_code_or_error_label, response_text).
    """
    data = {
        "build-name": PUBLISH_BUILD_NAME,
        "organisation-name": organisation,
        "environment-name": PUBLISH_ENVIRONMENT_NAME,
    }

    opened_files = [open(path, "rb") for path in yaml_files]
    try:
        files = [
            (os.path.basename(path), (os.path.basename(path), handle))
            for path, handle in zip(yaml_files, opened_files)
        ]
        response = requests.post(PUBLISH_URL, data=data, files=files, verify=False, timeout=60)
        return response.ok, response.status_code, response.text
    except requests.RequestException as e:
        return False, "request_error", str(e)
    finally:
        for handle in opened_files:
            handle.close()


def publish_repository(repo_name, repo_path, failure_log_lines):
    """
    Publish one repository's YAML files to PUBLISH_URL, once per
    organisation found in its publish.jenkins file. Prints one line of
    output per organisation. Appends details of any failed call to
    failure_log_lines (written out to a log file afterwards).

    Returns a status string: "published", "partial_failure", "failed",
    "publish_jenkins_not_found", "no_organisations_found", "no_yaml_files".
    """
    organisations = find_publish_organisations(repo_path)
    if organisations is None:
        print(f"repository: {repo_name} - {PUBLISH_JENKINS_FILENAME} not found")
        return "publish_jenkins_not_found"

    if not organisations:
        print(f"repository: {repo_name} - no organisations found in {PUBLISH_JENKINS_FILENAME}")
        return "no_organisations_found"

    yaml_files = find_yaml_files(repo_path)
    if not yaml_files:
        print(f"repository: {repo_name} - no YAML files found to publish")
        return "no_yaml_files"

    results = []
    for organisation in organisations:
        ok, status_code, response_text = publish_to_organisation(yaml_files, organisation)
        results.append(ok)
        if ok:
            print(f"repository: {repo_name} - published to '{organisation}' (HTTP {status_code})")
        else:
            print(f"repository: {repo_name} - FAILED publishing to '{organisation}' (HTTP {status_code})")
            failure_log_lines.append(
                f"repository: {repo_name}\n"
                f"organisation-name: {organisation}\n"
                f"yaml files: {', '.join(os.path.basename(p) for p in yaml_files)}\n"
                f"result: {status_code}\n"
                f"response:\n{response_text}\n"
                f"{'-' * 70}\n"
            )

    if all(results):
        return "published"
    if any(results):
        return "partial_failure"
    return "failed"


def run_publish(args):
    """Standalone --publish flow: no CSV, no enrichment, just uploads."""
    repo_names = sorted(
        entry for entry in os.listdir(args.api_folder)
        if os.path.isdir(os.path.join(args.api_folder, entry))
    )

    if args.api_name:
        if args.api_name not in repo_names:
            print(f"API repository '{args.api_name}' not found in {args.api_folder}")
            return
        repo_names = [args.api_name]

    # Only publish repositories this tool actually changed (product file
    # modified in the git working tree); never blindly publish everything.
    print(f"Checking {len(repo_names)} repository(ies) for changes (git)...", flush=True)
    changed_repos = []
    for index, repo_name in enumerate(repo_names, start=1):
        print(f"  [{index}/{len(repo_names)}] {repo_name} ... ", end="", flush=True)
        if get_changed_product_file(os.path.join(args.api_folder, repo_name)):
            changed_repos.append(repo_name)
            print("changed -> will publish")
        else:
            print("no changes -> skip")

    print(
        f"Publishing {len(changed_repos)} of {len(repo_names)} repository(ies) "
        f"with changes from '{args.api_folder}' to {PUBLISH_URL}"
    )
    print()

    if not changed_repos:
        return

    statuses = []
    failure_log_lines = []
    for repo_name in changed_repos:
        repo_path = os.path.join(args.api_folder, repo_name)
        status = publish_repository(repo_name, repo_path, failure_log_lines)
        statuses.append(status)

    print_publish_summary(statuses, failure_log_lines)


def print_publish_summary(statuses, failure_log_lines):
    """Print the --publish run summary and write a log file if there were failures."""
    status_counts = collections.Counter(statuses)
    total = len(statuses)

    print()
    print("Publish summary:")
    print(f"  Repositories processed:              {total}")
    print(f"    Published (all orgs ok):           {status_counts['published']}")
    print(f"    Partial failure (some orgs ok):     {status_counts['partial_failure']}")
    print(f"    Failed (all orgs failed):          {status_counts['failed']}")
    print(f"    publish.jenkins not found:         {status_counts['publish_jenkins_not_found']}")
    print(f"    No organisations in publish.jenkins:{status_counts['no_organisations_found']}")
    print(f"    No YAML files found:               {status_counts['no_yaml_files']}")

    if failure_log_lines:
        log_file = f"bitbucket-enrichment-publish-{datetime.now().strftime('%Y%m%d-%H%M%S')}.log"
        with open(log_file, "w", encoding="utf-8") as f:
            f.writelines(failure_log_lines)
        print()
        print(f"  Details of failed publish calls written to: {log_file}")


def parse_failed_publishes(log_path):
    """
    Parse a publish failure log and return the (repo_name, organisation)
    pairs that failed, in file order, deduplicated.
    """
    text, _ = read_text_file(log_path)

    pairs = []
    seen = set()
    current_repo = None
    for line in text.splitlines():
        if line.startswith("repository:"):
            current_repo = line.split(":", 1)[1].strip()
        elif line.startswith("organisation-name:"):
            organisation = line.split(":", 1)[1].strip()
            key = (current_repo, organisation)
            if current_repo and organisation and key not in seen:
                seen.add(key)
                pairs.append(key)
    return pairs


def run_retry_publish(args):
    """Re-publish the failed (repository, organisation) pairs from a log file."""
    if not os.path.isfile(args.retry_log):
        print(f"ERROR: --retry-log '{args.retry_log}' is not a valid file")
        sys.exit(1)

    pairs = parse_failed_publishes(args.retry_log)

    if args.api_name:
        pairs = [(repo, org) for repo, org in pairs if repo == args.api_name]

    print(f"Retrying {len(pairs)} failed publish(es) from '{args.retry_log}' to {PUBLISH_URL}")
    print()

    if not pairs:
        return

    statuses = []
    failure_log_lines = []
    for index, (repo_name, organisation) in enumerate(pairs, start=1):
        print(f"  [{index}/{len(pairs)}] {repo_name} -> {organisation} ... ", end="", flush=True)

        repo_path = os.path.join(args.api_folder, repo_name)
        if not os.path.isdir(repo_path):
            print("repository folder not found")
            statuses.append("repo_not_found")
            continue

        yaml_files = find_yaml_files(repo_path)
        if not yaml_files:
            print("no YAML files found")
            statuses.append("no_yaml_files")
            continue

        ok, status_code, response_text = publish_to_organisation(yaml_files, organisation)
        if ok:
            print(f"published (HTTP {status_code})")
            statuses.append("published")
        else:
            print(f"FAILED (HTTP {status_code})")
            statuses.append("failed")
            failure_log_lines.append(
                f"repository: {repo_name}\n"
                f"organisation-name: {organisation}\n"
                f"yaml files: {', '.join(os.path.basename(p) for p in yaml_files)}\n"
                f"result: {status_code}\n"
                f"response:\n{response_text}\n"
                f"{'-' * 70}\n"
            )

    print_retry_publish_summary(statuses, failure_log_lines)


def print_retry_publish_summary(statuses, failure_log_lines):
    """Print the --retry-log run summary and write a log file if there were failures."""
    status_counts = collections.Counter(statuses)
    total = len(statuses)

    print()
    print("Retry summary:")
    print(f"  Publishes retried:                   {total}")
    print(f"    Published:                         {status_counts['published']}")
    print(f"    Failed again:                      {status_counts['failed']}")
    print(f"    Repository folder not found:       {status_counts['repo_not_found']}")
    print(f"    No YAML files found:               {status_counts['no_yaml_files']}")

    if failure_log_lines:
        log_file = f"bitbucket-enrichment-publish-{datetime.now().strftime('%Y%m%d-%H%M%S')}.log"
        with open(log_file, "w", encoding="utf-8") as f:
            f.writelines(failure_log_lines)
        print()
        print(f"  Details of publishes that failed again written to: {log_file}")


def run_git(repo_path, git_args, env=None):
    """Run a git command inside repo_path and return the CompletedProcess."""
    return subprocess.run(
        ["git", "-C", repo_path, *git_args],
        capture_output=True,
        text=True,
        env=env,
    )


def make_git_askpass_env(username, password):
    """
    Build an environment that feeds username/password to git without
    putting them on the command line or in the process list. Returns
    (env, askpass_path); the caller must delete askpass_path afterwards.
    """
    fd, path = tempfile.mkstemp(prefix="bb-askpass-", suffix=".sh")
    with os.fdopen(fd, "w") as f:
        f.write(
            "#!/usr/bin/env bash\n"
            'case "$1" in\n'
            '  Username*) echo "$GIT_ASKPASS_USER" ;;\n'
            '  Password*) echo "$GIT_ASKPASS_PASS" ;;\n'
            "esac\n"
        )
    os.chmod(path, stat.S_IRWXU)

    env = os.environ.copy()
    env["GIT_ASKPASS"] = path
    env["GIT_ASKPASS_USER"] = username
    env["GIT_ASKPASS_PASS"] = password
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env, path


def get_changed_product_file(repo_path):
    """
    Return the product file path if this tool's enrichment left it modified
    in repo_path's working tree, else None.
    """
    product_file = find_product_file(repo_path)
    if product_file is None:
        return None

    rel = os.path.relpath(product_file, repo_path)
    result = run_git(repo_path, ["status", "--porcelain", "--", rel])
    if result.returncode != 0:
        return None
    return product_file if result.stdout.strip() else None


def get_product_file_change_relative_to_target(repo_path):
    """
    Return the product file path if it differs from its content on
    PR_TARGET_BRANCH, else None. Unlike get_changed_product_file, this also
    catches changes already committed on the current local branch (e.g. a
    previous --create-pull-requests run committed and pushed, but the remote
    branch/PR was since deleted) - not just uncommitted working-tree edits.
    """
    product_file = find_product_file(repo_path)
    if product_file is None:
        return None

    rel = os.path.relpath(product_file, repo_path)
    result = run_git(repo_path, ["diff", "--quiet", PR_TARGET_BRANCH, "--", rel])
    return product_file if result.returncode != 0 else None


def local_branch_exists(repo_path, branch):
    """True if branch exists locally in repo_path."""
    result = run_git(repo_path, ["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"])
    return result.returncode == 0


def remote_branch_exists(repo_path, branch, git_env):
    """True if branch exists on the 'origin' remote (read-only, needs auth)."""
    result = run_git(repo_path, ["ls-remote", "--heads", "origin", branch], env=git_env)
    return result.returncode == 0 and bool(result.stdout.strip())


def get_origin_url(repo_path):
    """Return the 'origin' remote URL of repo_path, or None."""
    result = run_git(repo_path, ["remote", "get-url", "origin"])
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def parse_bitbucket_project_and_slug(remote_url):
    """
    Derive (project_key, repo_slug) from a Bitbucket Data Center remote URL.
    Handles the HTTP '/scm/<PROJ>/<slug>.git' form and the SSH
    'ssh://git@host:7999/<PROJ>/<slug>.git' / 'git@host:<PROJ>/<slug>.git'
    forms. Returns (None, None) if it can't be parsed.
    """
    url = remote_url.strip()
    if url.endswith(".git"):
        url = url[:-4]

    match = re.search(r"/scm/([^/]+)/([^/]+)$", url)
    if match:
        return match.group(1), match.group(2)

    match = re.search(r"^ssh://[^/]+/([^/]+)/([^/]+)$", url)
    if match:
        return match.group(1), match.group(2)

    match = re.search(r":([^/:]+)/([^/]+)$", url)
    if match:
        return match.group(1), match.group(2)

    return None, None


def create_bitbucket_pull_request(project_key, slug, branch_name, title, username, password):
    """
    Open a pull request from branch_name to PR_TARGET_BRANCH with no
    reviewers. Returns the requests.Response, or None on a transport error.
    """
    url = (
        f"https://{BITBUCKET_SERVER}/rest/api/1.0/projects/"
        f"{quote(project_key, safe='')}/repos/{quote(slug, safe='')}/pull-requests"
    )
    # Bitbucket Data Center requires the repository object on both refs, even
    # for a same-repository pull request, or it rejects the call with HTTP 400.
    repository_ref = {"slug": slug, "project": {"key": project_key}}
    payload = {
        "title": title,
        "fromRef": {"id": f"refs/heads/{branch_name}", "repository": repository_ref},
        "toRef": {"id": f"refs/heads/{PR_TARGET_BRANCH}", "repository": repository_ref},
        "reviewers": [],
    }
    try:
        return requests.post(url, json=payload, auth=(username, password), verify=False, timeout=60)
    except requests.RequestException:
        return None


def create_pull_request_for_repository(
    repo_name, repo_path, product_file, args, git_env, username, password, failure_log_lines
):
    """
    Put the changed product file on --branch-name, push it, and open a PR
    against 'develop'. Honors --clean-branch and --test. Returns a status
    string used by the run summary.
    """
    rel_product = os.path.relpath(product_file, repo_path)

    origin_url = get_origin_url(repo_path)
    project_key, slug = parse_bitbucket_project_and_slug(origin_url or "")
    if not project_key or not slug:
        print(f"repository: {repo_name} - could not determine Bitbucket project/repo from origin remote")
        return "remote_parse_failed"

    if args.test:
        local = local_branch_exists(repo_path, args.branch_name)
        remote = remote_branch_exists(repo_path, args.branch_name, git_env)
        clean_note = " (would clean existing branch first)" if args.clean_branch else ""
        print(
            f"repository: {repo_name} - [test] would commit '{rel_product}' to branch "
            f"'{args.branch_name}', push, and open PR to '{PR_TARGET_BRANCH}'{clean_note} "
            f"[local branch exists: {local}, remote: {remote}]"
        )
        return "would_create"

    # --- clean the existing branch (local + remote) if requested ---
    if args.clean_branch:
        checkout = run_git(repo_path, ["checkout", PR_TARGET_BRANCH], env=git_env)
        if checkout.returncode != 0:
            print(f"repository: {repo_name} - FAILED to checkout '{PR_TARGET_BRANCH}': {checkout.stderr.strip()}")
            return "branch_op_failed"
        if local_branch_exists(repo_path, args.branch_name):
            run_git(repo_path, ["branch", "-D", args.branch_name])
        if remote_branch_exists(repo_path, args.branch_name, git_env):
            run_git(repo_path, ["push", "origin", "--delete", args.branch_name], env=git_env)

    # Reuse an already-existing local branch (e.g. left behind by a previous
    # run whose remote branch/PR was since deleted) instead of failing on
    # 'checkout -b' because the branch already exists.
    if local_branch_exists(repo_path, args.branch_name):
        checkout = run_git(repo_path, ["checkout", args.branch_name])
        if checkout.returncode != 0:
            print(
                f"repository: {repo_name} - FAILED to checkout existing branch "
                f"'{args.branch_name}': {checkout.stderr.strip()}"
            )
            return "branch_op_failed"
    else:
        create = run_git(repo_path, ["checkout", "-b", args.branch_name])
        if create.returncode != 0:
            print(f"repository: {repo_name} - FAILED to create branch '{args.branch_name}': {create.stderr.strip()}")
            return "branch_op_failed"

    # Only commit if the product file isn't already committed on this branch
    # (it may already be, if we just reused a branch from a previous run).
    status = run_git(repo_path, ["status", "--porcelain", "--", rel_product])
    if status.stdout.strip():
        add = run_git(repo_path, ["add", "--", rel_product])
        if add.returncode != 0:
            print(f"repository: {repo_name} - FAILED to stage '{rel_product}': {add.stderr.strip()}")
            return "commit_failed"

        commit = run_git(repo_path, ["commit", "-m", args.commit_message])
        if commit.returncode != 0:
            print(f"repository: {repo_name} - FAILED to commit: {commit.stderr.strip()}")
            return "commit_failed"

    push = run_git(repo_path, ["push", "--set-upstream", "origin", args.branch_name], env=git_env)
    if push.returncode != 0:
        print(f"repository: {repo_name} - FAILED to push branch '{args.branch_name}'")
        failure_log_lines.append(
            f"repository: {repo_name}\n"
            f"step: git push\n"
            f"branch: {args.branch_name}\n"
            f"stderr:\n{push.stderr.strip()}\n"
            f"{'-' * 70}\n"
        )
        return "push_failed"

    response = create_bitbucket_pull_request(
        project_key, slug, args.branch_name, args.commit_message, username, password
    )
    if response is not None and response.ok:
        print(f"repository: {repo_name} - PR opened ({args.branch_name} -> {PR_TARGET_BRANCH})")
        return "pr_created"

    status_code = response.status_code if response is not None else "request_error"
    response_text = response.text if response is not None else "connection error"
    print(f"repository: {repo_name} - branch pushed but FAILED to open PR (HTTP {status_code})")
    failure_log_lines.append(
        f"repository: {repo_name}\n"
        f"step: create pull request\n"
        f"branch: {args.branch_name} -> {PR_TARGET_BRANCH}\n"
        f"result: {status_code}\n"
        f"response:\n{response_text}\n"
        f"{'-' * 70}\n"
    )
    return "pr_failed"


def run_create_pull_requests(args):
    """Standalone --create-pull-requests flow: branch, commit, push, open PRs."""
    if not args.branch_name:
        print("ERROR: --branch-name is required with --create-pull-requests")
        sys.exit(1)
    if not args.commit_message:
        print("ERROR: --commit-message is required with --create-pull-requests")
        sys.exit(1)

    repo_names = sorted(
        entry for entry in os.listdir(args.api_folder)
        if os.path.isdir(os.path.join(args.api_folder, entry))
    )

    if args.api_name:
        if args.api_name not in repo_names:
            print(f"API repository '{args.api_name}' not found in {args.api_folder}")
            return
        repo_names = [args.api_name]

    username = input("Bitbucket username: ").strip()
    password = getpass.getpass("Bitbucket password (or personal access token): ")
 
    git_env, askpass_path = make_git_askpass_env(username, password)
    try:
        # 1. Find the repositories this tool actually changed, relative to
        #    PR_TARGET_BRANCH. This also catches changes already committed
        #    on the current local branch by a previous run (e.g. the remote
        #    branch/PR was deleted since), not just uncommitted edits.
        print(f"Checking {len(repo_names)} repository(ies) for changes (git)...", flush=True)
        repos_with_changes = []
        for index, repo_name in enumerate(repo_names, start=1):
            print(f"  [{index}/{len(repo_names)}] {repo_name} ... ", end="", flush=True)
            repo_path = os.path.join(args.api_folder, repo_name)
            product_file = get_product_file_change_relative_to_target(repo_path)
            if product_file:
                repos_with_changes.append((repo_name, repo_path, product_file))
                print("changed -> will submit")
            else:
                print("no changes -> skip")

        print(f"{len(repos_with_changes)} of {len(repo_names)} repository(ies) have changes to submit")
        print()

        if not repos_with_changes:
            return

        # 2. Pre-flight: refuse to touch anything if the branch already
        #    exists somewhere and we were not told to clean it first.
        print(
            f"Checking branch '{args.branch_name}' (local + remote) in "
            f"{len(repos_with_changes)} repository(ies)...",
            flush=True,
        )
        # A local-only branch (no remote) is safe to reuse - it's most likely
        # this tool's own branch from a previous run whose remote branch/PR
        # was since deleted. Only a branch that still exists on the remote
        # is treated as a conflict requiring --clean-branch.
        existing = []
        for index, (repo_name, repo_path, _) in enumerate(repos_with_changes, start=1):
            print(f"  [{index}/{len(repos_with_changes)}] {repo_name} ... ", end="", flush=True)
            local = local_branch_exists(repo_path, args.branch_name)
            remote = remote_branch_exists(repo_path, args.branch_name, git_env)
            if remote:
                existing.append((repo_name, local, remote))
                where = ", ".join(w for w, present in (("local", local), ("remote", remote)) if present)
                print(f"branch exists ({where})")
            elif local:
                print("local branch already exists (no remote) -> will reuse")
            else:
                print("branch free")

        if existing and not args.clean_branch:
            print(
                f"ERROR: branch '{args.branch_name}' already exists in "
                f"{len(existing)} repository(ies). Aborting without changes."
            )
            print("Re-run with --clean-branch to delete and recreate it.")
            for repo_name, local, remote in existing:
                where = ", ".join(w for w, present in (("local", local), ("remote", remote)) if present)
                print(f"  - {repo_name}: {where}")
            return

        # 3. Process each changed repository.
        statuses = []
        failure_log_lines = []
        for repo_name, repo_path, product_file in repos_with_changes:
            status = create_pull_request_for_repository(
                repo_name, repo_path, product_file, args, git_env, username, password, failure_log_lines
            )
            statuses.append(status)

        print_pull_request_summary(statuses, failure_log_lines, args.test)
    finally:
        try:
            os.remove(askpass_path)
        except OSError:
            pass


def print_pull_request_summary(statuses, failure_log_lines, test_mode):
    """Print the --create-pull-requests run summary and write a failure log."""
    status_counts = collections.Counter(statuses)
    total = len(statuses)

    print()
    print("Pull request summary:")
    print(f"  Repositories with changes processed: {total}")
    if test_mode:
        print(f"    Would create PR (test mode):       {status_counts['would_create']}")
    else:
        print(f"    Pull requests opened:              {status_counts['pr_created']}")
        print(f"    Branch pushed but PR failed:       {status_counts['pr_failed']}")
        print(f"    Push failed:                       {status_counts['push_failed']}")
        print(f"    Commit/stage failed:               {status_counts['commit_failed']}")
        print(f"    Branch operation failed:           {status_counts['branch_op_failed']}")
    print(f"    Could not parse origin remote:     {status_counts['remote_parse_failed']}")

    if failure_log_lines:
        log_file = f"bitbucket-enrichment-pullrequest-{datetime.now().strftime('%Y%m%d-%H%M%S')}.log"
        with open(log_file, "w", encoding="utf-8") as f:
            f.writelines(failure_log_lines)
        print()
        print(f"  Details of failed operations written to: {log_file}")


def resolve_fix_base_ref(repo_path):
    """Return a usable ref for FIX_BASE_BRANCH in this repo: local branch, origin remote, or None."""
    for candidate in (FIX_BASE_BRANCH, f"origin/{FIX_BASE_BRANCH}"):
        result = run_git(repo_path, ["rev-parse", "--verify", "--quiet", candidate])
        if result.returncode == 0:
            return candidate
    return None


def _collapse_whitespace(lines):
    """Collapse all whitespace so re-wrapped text can be compared as one string."""
    return re.sub(r"\s+", " ", " ".join(lines)).strip()


def product_file_has_rewrap(repo_path, base_ref, rel_path):
    """
    True if the product file's diff against base_ref contains at least one
    hunk that is a pure line-wrap: the removed line(s) and added line(s) are
    the same text once whitespace is collapsed, just split onto more lines.
    This is the fingerprint of PyYAML's default-width folding.
    """
    result = run_git(repo_path, ["diff", "--no-color", "-U0", base_ref, "--", rel_path])
    if result.returncode != 0 or not result.stdout:
        return False

    removed, added = [], []
    in_hunk = False

    def hunk_is_rewrap():
        return bool(
            removed and added and len(added) > len(removed)
            and _collapse_whitespace(removed) == _collapse_whitespace(added)
        )

    for line in result.stdout.splitlines():
        if line.startswith("@@"):
            if hunk_is_rewrap():
                return True
            removed, added = [], []
            in_hunk = True
            continue
        if not in_hunk:
            continue
        if line.startswith("-") and not line.startswith("---"):
            removed.append(line[1:])
        elif line.startswith("+") and not line.startswith("+++"):
            added.append(line[1:])
    return hunk_is_rewrap()


def unwrap_product_file(product_file):
    """
    Re-emit product_file with line-wrapping disabled, undoing PyYAML's folding
    of long string values. Returns True if the file content changed, False if
    it was already unwrapped (or could not be parsed as YAML).
    """
    text, encoding = read_text_file(product_file)
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        return False
    if not isinstance(data, dict):
        return False

    fixed = yaml.dump(
        data,
        sort_keys=False,
        default_flow_style=False,
        allow_unicode=True,
        width=FIX_DUMP_WIDTH,
    )
    if fixed == text:
        return False

    try:
        with open(product_file, "w", encoding=encoding) as f:
            f.write(fixed)
    except UnicodeEncodeError:
        with open(product_file, "w", encoding="utf-8") as f:
            f.write(fixed)
    return True


def get_current_branch(repo_path):
    """Return repo_path's current branch name, or None (e.g. detached HEAD)."""
    result = run_git(repo_path, ["rev-parse", "--abbrev-ref", "HEAD"])
    if result.returncode != 0:
        return None
    branch = result.stdout.strip()
    return branch if branch and branch != "HEAD" else None


def fix_repository_string_fuckup(repo_name, repo_path, commit_message, test_mode, git_env):
    """
    Repair one repository's product file if an earlier enrichment run folded
    its long strings across lines. Returns a status string used by the summary:
        "fixed", "would_fix", "no_fuckup", "product_not_found",
        "no_base_ref", "detached_head", "commit_failed", "push_failed".
    """
    product_file = find_product_file(repo_path)
    if product_file is None:
        print(f"repository: {repo_name} - product file not found")
        return "product_not_found"

    base_ref = resolve_fix_base_ref(repo_path)
    if base_ref is None:
        print(f"repository: {repo_name} - no '{FIX_BASE_BRANCH}' ref to compare against")
        return "no_base_ref"

    rel_product = os.path.relpath(product_file, repo_path)
    if not product_file_has_rewrap(repo_path, base_ref, rel_product):
        print(f"repository: {repo_name} - no line-wrap corruption detected")
        return "no_fuckup"

    if test_mode:
        print(f"repository: {repo_name} - [test] would unwrap '{rel_product}', commit and push")
        return "would_fix"

    if not unwrap_product_file(product_file):
        print(f"repository: {repo_name} - nothing to unwrap after reparse")
        return "no_fuckup"

    branch = get_current_branch(repo_path)
    if branch is None:
        print(f"repository: {repo_name} - cannot commit, repository is in detached HEAD")
        return "detached_head"

    add = run_git(repo_path, ["add", "--", rel_product])
    if add.returncode != 0:
        print(f"repository: {repo_name} - FAILED to stage '{rel_product}': {add.stderr.strip()}")
        return "commit_failed"

    commit = run_git(repo_path, ["commit", "-m", commit_message])
    if commit.returncode != 0:
        print(f"repository: {repo_name} - FAILED to commit: {commit.stderr.strip()}")
        return "commit_failed"

    push = run_git(repo_path, ["push", "origin", branch], env=git_env)
    if push.returncode != 0:
        print(f"repository: {repo_name} - unwrapped and committed but FAILED to push '{branch}': {push.stderr.strip()}")
        return "push_failed"

    print(f"repository: {repo_name} - unwrapped '{rel_product}', committed and pushed to '{branch}'")
    return "fixed"


def run_fix_llm_string_fuckup(args):
    """Standalone --fix-llm-string-fuckup flow: unwrap folded strings, commit, push."""
    repo_names = sorted(
        entry for entry in os.listdir(args.api_folder)
        if os.path.isdir(os.path.join(args.api_folder, entry))
    )

    if args.api_name:
        if args.api_name not in repo_names:
            print(f"API repository '{args.api_name}' not found in {args.api_folder}")
            return
        repo_names = [args.api_name]

    commit_message = args.commit_message or FIX_DEFAULT_COMMIT_MESSAGE

    git_env = None
    askpass_path = None
    if not args.test:
        username = input("Bitbucket username: ").strip()
        password = getpass.getpass("Bitbucket password (or personal access token): ")
        git_env, askpass_path = make_git_askpass_env(username, password)

    print(f"Checking {len(repo_names)} repository(ies) for string line-wrap corruption...")
    print()

    try:
        statuses = []
        for repo_name in repo_names:
            repo_path = os.path.join(args.api_folder, repo_name)
            status = fix_repository_string_fuckup(
                repo_name, repo_path, commit_message, args.test, git_env
            )
            statuses.append(status)
    finally:
        if askpass_path:
            try:
                os.remove(askpass_path)
            except OSError:
                pass

    print_fix_summary(statuses, args.test)


def print_fix_summary(statuses, test_mode):
    """Print the --fix-llm-string-fuckup run summary."""
    status_counts = collections.Counter(statuses)
    total = len(statuses)

    print()
    print("Fix summary:")
    print(f"  Repositories processed:            {total}")
    if test_mode:
        print(f"    Would be fixed (test mode):      {status_counts['would_fix']}")
    else:
        print(f"    Fixed (unwrapped + pushed):      {status_counts['fixed']}")
        print(f"    Unwrapped but push failed:       {status_counts['push_failed']}")
        print(f"    Commit/stage failed:             {status_counts['commit_failed']}")
        print(f"    Detached HEAD (not committed):   {status_counts['detached_head']}")
    print(f"    No corruption detected:            {status_counts['no_fuckup']}")
    print(f"    Product file not found:            {status_counts['product_not_found']}")
    print(f"    No '{FIX_BASE_BRANCH}' ref to compare:        {status_counts['no_base_ref']}")


def enrich_product_data(product_data, csv_entry):
    """
    Mutate product_data (the parsed YAML dict) in place using csv_entry.

    Returns (changes, flags):
        changes: list of human-readable change descriptions (for the
                 one-line-per-repository console output)
        flags:   dict of booleans/counts used to build the run summary
    """
    changes = []
    flags = {
        "classification_added": False,
        "classification_updated": False,
        "factory_name_added": False,
        "factory_name_updated": False,
        "link_added": False,
        "link_updated": False,
        "categories_added": 0,
    }

    x_bec = product_data.get("x-bec-information")
    if x_bec is None:
        x_bec = {}
        product_data["x-bec-information"] = x_bec

    # --- classification ---
    if csv_entry["classification"]:
        old = x_bec.get("classification")
        new = csv_entry["classification"]
        if old != new:
            x_bec["classification"] = new
            if old:
                flags["classification_updated"] = True
                changes.append("updated classification")
            else:
                flags["classification_added"] = True
                changes.append("added classification")

    # --- factory-name ---
    if csv_entry["factory_name"]:
        old = x_bec.get("factory-name")
        new = csv_entry["factory_name"]
        if old != new:
            x_bec["factory-name"] = new
            if old:
                flags["factory_name_updated"] = True
                changes.append("updated factory-name")
            else:
                flags["factory_name_added"] = True
                changes.append("added factory-name")

    # --- data-sharing-declaration ---
    if csv_entry["link"]:
        old = x_bec.get("data-sharing-declaration")
        new = csv_entry["link"]
        if old != new:
            x_bec["data-sharing-declaration"] = new
            if old:
                flags["link_updated"] = True
                changes.append("updated data-sharing-declaration")
            else:
                flags["link_added"] = True
                changes.append("added data-sharing-declaration")

    # --- categories (info.categories, add-only) ---
    if csv_entry["categories"]:
        info = product_data.get("info")
        if info is None:
            info = {}
            product_data["info"] = info

        categories = info.get("categories")
        if categories is None:
            categories = []
            info["categories"] = categories

        for category in csv_entry["categories"]:
            if category not in categories:
                categories.append(category)
                flags["categories_added"] += 1
                changes.append(f"added category '{category}'")

    return changes, flags


def process_repository(repo_name, repo_path, csv_data, test_mode):
    """
    Process a single repository folder. Prints one line of output.
    Returns (status, flags, invalid_values) for the run summary:
        status is one of: "written", "no_changes", "product_not_found",
                           "yaml_error", "empty_product_file",
                           "missing_info_name", "no_csv_match", "write_error"
        flags is the dict returned by enrich_product_data (all False/0
        when no enrichment happened).
        invalid_values is the list returned by find_invalid_values (empty
        when there was no CSV match to check).
    """
    empty_flags = {
        "classification_added": False,
        "classification_updated": False,
        "factory_name_added": False,
        "factory_name_updated": False,
        "link_added": False,
        "link_updated": False,
        "categories_added": 0,
    }

    product_file = find_product_file(repo_path)
    if product_file is None:
        print(f"repository: {repo_name} - product file not found")
        return "product_not_found", empty_flags, []

    text, encoding = read_text_file(product_file)
    try:
        product_data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        print(f"repository: {repo_name} - failed to parse YAML ({e})")
        return "yaml_error", empty_flags, []

    if not isinstance(product_data, dict):
        print(f"repository: {repo_name} - product file is empty or invalid")
        return "empty_product_file", empty_flags, []

    info = product_data.get("info") or {}
    info_name = (info.get("name") or "").strip()
    if not info_name:
        print(f"repository: {repo_name} - product file missing info.name")
        return "missing_info_name", empty_flags, []

    csv_entry = csv_data.get(info_name)
    if csv_entry is None:
        print(f"repository: {repo_name} - no CSV match for product name '{info_name}'")
        return "no_csv_match", empty_flags, []

    invalid_values = find_invalid_values(repo_name, info_name, csv_entry)

    changes, flags = enrich_product_data(product_data, csv_entry)

    if not changes:
        print(f"repository: {repo_name} - no changes")
        return "no_changes", flags, invalid_values

    print(f"repository: {repo_name} - {', '.join(changes)}")

    if test_mode:
        return "written", flags, invalid_values

    try:
        with open(product_file, "w", encoding=encoding) as f:
            yaml.dump(
                product_data,
                f,
                sort_keys=False,
                default_flow_style=False,
                allow_unicode=True,
            )
    except UnicodeEncodeError:
        # A value we inserted (e.g. from the CSV) can't be represented
        # in the file's original encoding - fall back to UTF-8 rather
        # than crashing or silently corrupting data.
        with open(product_file, "w", encoding="utf-8") as f:
            yaml.dump(
                product_data,
                f,
                sort_keys=False,
                default_flow_style=False,
                allow_unicode=True,
            )
        print(
            f"repository: {repo_name} - NOTE: content did not fit '{encoding}', "
            f"file was written as UTF-8 instead"
        )
    except OSError as e:
        print(f"repository: {repo_name} - ERROR writing file: {e}")
        return "write_error", flags, invalid_values

    return "written", flags, invalid_values


def main():
    parser = argparse.ArgumentParser(
        description="Enrich API product files with data from a CSV file."
    )
    parser.add_argument("--api-folder", required=True, help="Folder containing the cloned API repositories")
    parser.add_argument("--csv", dest="csv_file", help="CSV file with enrichment data (required unless --publish)")
    parser.add_argument("--test", action="store_true", help="Dry run: print changes but do not write files")
    parser.add_argument("--api-name", help="Only process this one repository (folder name)")
    parser.add_argument(
        "--publish",
        action="store_true",
        help="Publish each repository's YAML files to the publish server instead of enriching (standalone, no CSV)",
    )
    parser.add_argument(
        "--create-pull-requests",
        action="store_true",
        dest="create_pull_requests",
        help="Branch, commit and open a Bitbucket PR for each repo this tool changed (standalone, no CSV)",
    )
    parser.add_argument("--branch-name", help="Branch to create/push for --create-pull-requests")
    parser.add_argument("--commit-message", help="Commit message (and PR title) for --create-pull-requests")
    parser.add_argument(
        "--clean-branch",
        action="store_true",
        help="With --create-pull-requests: delete --branch-name locally and remotely before recreating it",
    )
    parser.add_argument(
        "--retry-log",
        help="Re-publish the failed (repository, organisation) pairs recorded in a previous publish log file",
    )
    parser.add_argument(
        "--fix-llm-string-fuckup",
        action="store_true",
        dest="fix_llm_string_fuckup",
        help="Unwrap product-file strings an earlier enrichment run folded across lines, then commit and push (standalone, no CSV)",
    )
    args = parser.parse_args()

    if not os.path.isdir(args.api_folder):
        print(f"ERROR: --api-folder '{args.api_folder}' is not a valid directory")
        sys.exit(1)

    if args.retry_log:
        run_retry_publish(args)
        return

    if args.fix_llm_string_fuckup:
        run_fix_llm_string_fuckup(args)
        return

    if args.publish:
        run_publish(args)
        return

    if args.create_pull_requests:
        run_create_pull_requests(args)
        return

    if args.clean_branch:
        print("ERROR: --clean-branch is only valid together with --create-pull-requests")
        sys.exit(1)

    if not args.csv_file:
        print("ERROR: --csv is required unless --publish is set")
        sys.exit(1)

    if not os.path.isfile(args.csv_file):
        print(f"ERROR: --csv '{args.csv_file}' is not a valid file")
        sys.exit(1)

    csv_data, csv_line_count = read_csv(args.csv_file)

    repo_names = sorted(
        entry for entry in os.listdir(args.api_folder)
        if os.path.isdir(os.path.join(args.api_folder, entry))
    )

    print(f"Found {len(repo_names)} API repositories in '{args.api_folder}'")
    print(f"CSV file '{args.csv_file}' has {csv_line_count} lines")
    print()

    if args.api_name:
        repo_path = os.path.join(args.api_folder, args.api_name)
        if not os.path.isdir(repo_path):
            print(f"API repository '{args.api_name}' not found in {args.api_folder}")
            return
        status, flags, invalid_values = process_repository(args.api_name, repo_path, csv_data, args.test)
        print_summary([status], [flags], args.test, invalid_values)
        return

    statuses = []
    all_flags = []
    all_invalid_values = []
    for entry in repo_names:
        repo_path = os.path.join(args.api_folder, entry)
        status, flags, invalid_values = process_repository(entry, repo_path, csv_data, args.test)
        statuses.append(status)
        all_flags.append(flags)
        all_invalid_values.extend(invalid_values)

    print_summary(statuses, all_flags, args.test, all_invalid_values)


def print_summary(statuses, all_flags, test_mode, invalid_values):
    """Print the run summary. Used for both --test and normal runs."""
    status_counts = collections.Counter(statuses)

    total = len(statuses)
    matched = status_counts["written"] + status_counts["no_changes"]
    unmatched = total - matched

    added_category_files = sum(1 for f in all_flags if f["categories_added"] > 0)
    total_categories_added = sum(f["categories_added"] for f in all_flags)
    added_classification_files = sum(1 for f in all_flags if f["classification_added"])
    added_factory_name_files = sum(1 for f in all_flags if f["factory_name_added"])
    added_link_files = sum(1 for f in all_flags if f["link_added"])
    updated_classification_files = sum(1 for f in all_flags if f["classification_updated"])
    updated_factory_name_files = sum(1 for f in all_flags if f["factory_name_updated"])
    updated_link_files = sum(1 for f in all_flags if f["link_updated"])

    written_label = "Would be written (test mode)" if test_mode else "Written"

    print()
    print("Summary:")
    print(f"  Repositories processed:            {total}")
    print(f"  Matched a CSV row:                 {matched}")
    print(f"    {written_label + ':':<34} {status_counts['written']}")
    print(f"    Already up to date (no changes): {status_counts['no_changes']}")
    print(f"  Not matched / not processed:       {unmatched}")
    print(f"    No CSV match:                    {status_counts['no_csv_match']}")
    print(f"    Product file not found:          {status_counts['product_not_found']}")
    if status_counts["yaml_error"]:
        print(f"    Product file failed to parse:    {status_counts['yaml_error']}")
    if status_counts["empty_product_file"]:
        print(f"    Product file empty/invalid:      {status_counts['empty_product_file']}")
    if status_counts["missing_info_name"]:
        print(f"    Product file missing info.name:  {status_counts['missing_info_name']}")
    if status_counts["write_error"]:
        print(f"    Failed to write:                 {status_counts['write_error']}")

    print()
    print(f"  Of the {status_counts['written']} file(s) {written_label.lower()}, fields changed:")
    print(f"    Category added:                  {added_category_files} files ({total_categories_added} categories total)")
    print(f"    Classification added:            {added_classification_files}")
    print(f"    Classification updated:          {updated_classification_files}")
    print(f"    Factory name added:              {added_factory_name_files}")
    print(f"    Factory name updated:            {updated_factory_name_files}")
    print(f"    Data sharing link added:         {added_link_files}")
    print(f"    Data sharing link updated:       {updated_link_files}")

    print()
    print(f"  Values not in the allowed lists:  {len(invalid_values)}")
    if invalid_values:
        for repo_name, product_name, field, value in invalid_values:
            print(f"    repository: {repo_name}, product: {product_name} - {field} '{value}' not in allowed list")


if __name__ == "__main__":
    main()