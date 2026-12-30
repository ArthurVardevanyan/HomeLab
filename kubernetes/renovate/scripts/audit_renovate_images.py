#!/usr/bin/env python3
"""Audit every image/version pin in the repo against the Renovate managers.

Classifies each pin as MANAGED (a manager parses it: the ``# renovate:``
comment anchors to it, or a built-in manager covers it natively), INVISIBLE
(a comment exists but no manager can extract a version -- the silent-skip
bug class; CI gate: exit non-zero), UNMANAGED-INTENTIONAL (deliberately not
managed: manual-CRD operator pins, mutable/floating tags, digest-only pins,
repo-only refs, ``# manual pin:`` markers, deliberate-keep paths), or
UNMANAGED (no comment; candidate for management).

Managers are read at runtime from ``kubernetes/renovate/base/config.json``
(the in-cluster renovate CronJob config) and ``renovate.json`` (repo root),
so the audit tests the *exact* configured regexes (including the generic
``*.yaml`` manager); built-ins needing no config (dockerfile FROM, pre-commit
rev, github-actions uses) are modeled too.

REVIEW flags (non-fatal) cover the bugs found live in Dec 2026:

- ``versioning=regex:`` capturing a per-build hash: regex versioning
  overrides ``isCompatible()`` and requires capture groups to match EXACTLY
  between current and candidate, so a hash capture silently blocks every
  update (searxng, #1068). ``versioning=loose`` does NOT override
  ``isCompatible()`` (base = isValid only) -- the known-good pattern for
  date-hash tags.
- docker tags with a moving hash suffix: default versioning's
  ``isCompatible`` requires exact suffix equality (and parses ``-hash`` as
  suffix, NOT prerelease), so such pins can never auto-update either.
- comment ``depName`` not matching the image ref on the pin line (pr-agent,
  #1070: ``depName=pragent`` vs ``docker.io/pragent/pr-agent``).
- unknown ``datasource`` without a matching ``customDatasources`` mapping
  (jellyfin-ffmpeg7).
- renovate comments on manual-CRD operator/controller pins: CRD-coupled
  operator-itself images carry NO comment (the comment is the renovate
  trigger; a bare image bump without coordinated CRD/schema work is
  unsafe). Reference cases: argocd is an operator INSTANCE deployed as an
  app (management fine, deliberately exempt); stackrox-operator, velero
  core, cert-manager, trust-manager and CNPG operator are operator-itself
  binaries (cleanup PRs #1064/#1065/#1071 merged). Name-heuristic matches
  outside the hard set are REVIEW flags, never hard findings.

Non-image pins (ansible package versions, binary download URLs, npm lists)
are outside the image audit: a comment anchoring to one is a warning (stale
comment, not CI-gating); ``# TODO: renovate:`` markers are skipped entirely.

Usage:
    audit_renovate_images.py                  # text report, exit 1 on INVISIBLE
    audit_renovate_images.py --format tsv     # machine-readable, for diffs
    audit_renovate_images.py --update-readme  # regenerate README inventory
    audit_renovate_images.py --verify-deps    # opt-in slow mode (skopeo, 1 req/s)
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.abspath(os.path.join(SCRIPT_DIR, "../../.."))

SKIP_DIRS = {".git", ".venv", "venv", "__pycache__", "node_modules", ".terraform", ".history"}

# A valid renovate comment: '#' + 'renovate:' as the first tokens.
# Commented-out blocks do not count -- Renovate's own regexes cannot match
# them either (the '#' on the pinned line breaks the key anchor).
VALID_COMMENT_RE = re.compile(r"^\s*#\s*renovate:")

# === Pin detection ===

# Keys whose value is an image reference: 'image', 'imageName', 'solverImage',
# 'initdbImage', ... (case-insensitive). The match is end-anchored, so keys
# that merely mention images but hold something else (imagePullPolicy,
# imagePullSecrets, imageTagMirrors, osImageURL, imageMinimumGCAge, ...) are
# excluded; the explicit imagePullPolicy check in is_image_key() is
# belt-and-braces.
IMAGE_KEY_RE = re.compile(r"(?i)image(name)?$")

# YAML pin line: optional list dash, then 'key: value'
YAML_KEY_RE = re.compile(r"^\s*(?:-\s+)?(?P<key>[\w.\-]+):\s*(?P<value>.*?)\s*$")

# Arg-style image pin inside a list item: '- --acme-http01-solver-image=ref'
ARG_IMAGE_RE = re.compile(r"^\s*-\s+--[\w.\-]*image=(?P<ref>\S+)")

# Containerfile/Dockerfile
FROM_RE = re.compile(r"^\s*FROM\s+(?P<ref>\S+)")
ENV_VERSION_RE = re.compile(r"^\s*(?:ENV|ARG)\s+[A-Z][A-Z0-9_]*_VERSION=(?P<value>\S+)")
# Indented 'NAME_VERSION=value' continuation lines inside 'ENV \' blocks
ENV_CONT_RE = re.compile(r"^\s+[A-Z][A-Z0-9_]*_VERSION=\S+")

# github-actions
USES_RE = re.compile(r"^\s*-\s*uses:\s*(?P<ref>\S+)")

# Floating/mutable tags: renovate cannot propose a meaningful update for
# these (the tag is rebuilt in place).
FLOATING_TAGS = {"latest", "not_latest", "main", "master", "release", "testing",
                 "stable", "edge", "nightly", "dev", "snapshot"}

# Pin kinds that belong to the image audit. A renovate comment that no
# manager can parse is a fatal INVISIBLE finding only when it anchors to one
# of these; comments above other pins (ansible package versions, binary
# download URLs -- kind 'url'/'pkg') are out-of-scope warnings.
IMAGE_SCOPE_KINDS = {"image", "image-repo", "from", "arg-image", "uses",
                     "rev", "cluster-version", "version-digest", "env-version"}

# Paths whose uncommented pins are deliberate keeps (do-not-touch list):
# updated by platform processes or vendored by hand, never by renovate.
KEEP_PATH_PREFIXES = (
    "okd/",
    "sandbox/",
    "kubernetes/kubevirt/",
    "kubernetes/smoke-tests/",
    "kubernetes/loki-operator/",
    "kubernetes/openshift-logging/",
    "kubernetes/network-observability/",
    "tekton/tasks/k8s-deploy/",
)

# === Policy sets ===

# CRD-coupled operator/controller pins (operator-itself class): image bumps
# require coordinated CRD/schema regeneration, so they must NOT carry
# renovate comments (the comment is the trigger); a comment on any of these
# is a policy violation finding. Keys are normalized depNames. Reference
# cases (user decisions, Dec 2026) and rationale: module docstring --
# argocd is deliberately exempt (operator INSTANCE deployed as an app);
# cleanup PRs #1064/#1065/#1071 have since merged for the operator-itself
# binaries listed here.
MANUAL_CRD_DEPNAMES = {
    "docker.io/velero/velero": "velero core/node-agent: CRDs ship with the release",
    "quay.io/jetstack/cert-manager-controller": "cert-manager core: CRDs ship with the release",
    "quay.io/jetstack/cert-manager-cainjector": "cert-manager core: CRDs ship with the release",
    "quay.io/jetstack/cert-manager-webhook": "cert-manager core: CRDs ship with the release",
    "quay.io/jetstack/cert-manager-acmesolver": "version-locked to the cert-manager controller release",
    "quay.io/jetstack/trust-manager": "trust-manager: Bundle CRD coupled",
    "ghcr.io/cloudnative-pg/cloudnative-pg": "CNPG operator: CRDs/schema coupled",
    "quay.io/stackrox-io/stackrox-operator": "stackrox operator: CRD coupled",
}

# Heuristic for operator-ish images (name-based, best effort). A pin matching
# this but NOT in MANUAL_CRD_DEPNAMES gets a REVIEW flag when commented (not
# a hard policy finding) and a review update class -- when in doubt, REVIEW,
# never a hard finding.
OPERATOR_HEURISTIC_RE = re.compile(r"(?:^|[/._-])operator(?:$|[/._-])", re.IGNORECASE)

# Datasources that exist in Renovate (used to flag datasource=generic etc.).
KNOWN_DATASOURCES = {
    "docker", "github-releases", "github-tags", "gitlab-tags", "forgejo-tags",
    "npm", "pypi", "repology", "rpm", "deb", "apk", "golang-version",
    "go", "rubygems", "packagist", "maven", "gradle", "cargo", "helm",
    "docker-tag", "git-tags", "crates", "ruby-version", "node-version",
}

# versioning values that are safe defaults for their datasource (not flagged).
# 'loose' is the known-good pattern for date-hash tags: it does not override
# isCompatible(), so it applies no suffix filtering at all.
DEFAULT_VERSIONING = {
    "docker": {"docker"},
    "github-releases": {"semver"},
    "github-tags": {"semver"},
    "npm": {"semver"},
    "pypi": {"pep440"},
    "golang-version": {"semver"},
    "repology": {"semver"},
    "rpm": {"rpm"},
}
ALLOWED_VERSIONING = {"loose"}

# Tag suffix that looks like a per-build hash: -<7+ hex chars> at end of tag.
HASH_SUFFIX_RE = re.compile(r"-[0-9a-f]{7,}$")

# A currentValue that looks like a bare content hash rather than a version.
BARE_HASH_RE = re.compile(r"^[0-9a-f]{16,}$")

# Flavor-variant tags: '-<letter/underscore>...' after the version part
# (e.g. -github_app, -system-trixie, -ubi9, -rootless, -local).
FLAVOR_TAG_RE = re.compile(r"-[A-Za-z_]")

# Prerelease markers.
PRERELEASE_RE = re.compile(r"-(?:rc|beta|alpha|dev|pre)\b", re.IGNORECASE)

README_MARKER = ("<!-- BEGIN AUTO-GENERATED PIN INVENTORY "
                 "(kubernetes/renovate/scripts/audit_renovate_images.py) -->")
README_MARKER_END = ("<!-- END AUTO-GENERATED PIN INVENTORY "
                     "(kubernetes/renovate/scripts/audit_renovate_images.py) -->")
README_PATH = os.path.join(ROOT_DIR, "kubernetes/renovate/README.md")


# === Manager model ===

class Manager:
    """A regex custom manager (from config.json / renovate.json) or a
    built-in manager modeled by the audit."""

    def __init__(self, name, file_patterns, match_strings, builtin=False,
                 dep_name_template=None, datasource_template=None):
        self.name = name
        self.builtin = builtin
        self.file_patterns = [compile_manager_pattern(p) for p in file_patterns]
        self.match_strings = [to_python_regex(p) for p in match_strings]
        self.dep_name_template = dep_name_template
        self.datasource_template = datasource_template

    def applies_to(self, rel_path):
        if self.builtin:
            return True  # callers gate built-ins by file type themselves
        return any(p.search(rel_path) for p in self.file_patterns)


def compile_manager_pattern(pattern):
    """managerFilePatterns entries are '/regex/' or '/regex/flags' strings."""
    pattern = pattern.strip()
    if pattern.startswith("/") and len(pattern) > 1:
        # strip trailing flags: /re/flags
        body = pattern[1:]
        if body.endswith("/"):
            body = body[:-1]
        # split off flags after the last '/'
        idx = body.rfind("/")
        if idx != -1 and re.fullmatch(r"[a-z]*", body[idx + 1:]):
            body = body[: idx + 1]
        return re.compile(body)
    return re.compile(pattern)


def to_python_regex(pattern):
    """Convert a JS-style regex to Python: named groups (?<name>...) must
    become (?P<name>...). Lookbehinds ((?<=, (?<!) are left untouched."""
    return re.compile(re.sub(r"\(\?<(?![=!])", "(?P<", pattern))


def load_managers():
    """Load regex custom managers from the two config files in the repo."""
    managers = []
    configs = [
        ("kubernetes/renovate/base/config.json", "config.json"),
        ("renovate.json", "renovate.json"),
    ]
    for rel, label in configs:
        try:
            with open(os.path.join(ROOT_DIR, rel), encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, json.JSONDecodeError) as exc:
            print(f"WARNING: cannot load {rel}: {exc}", file=sys.stderr)
            continue
        for idx, cm in enumerate(data.get("customManagers", [])):
            if cm.get("customType") != "regex":
                continue
            name = f"{label}#{idx}:{cm.get('description') or cm.get('managerFilePatterns', ['?'])[0]}"
            managers.append(Manager(
                name,
                cm.get("managerFilePatterns", []),
                cm.get("matchStrings", []),
                dep_name_template=cm.get("depNameTemplate"),
                datasource_template=cm.get("datasourceTemplate"),
            ))
    # Built-in managers (need no config; enabled by default or via config.json).
    cfg = load_config_dict("kubernetes/renovate/base/config.json")
    if cfg.get("pre-commit", {}).get("enabled", False):
        managers.append(Manager("builtin:pre-commit", [], [], builtin=True))
    managers.append(Manager("builtin:dockerfile", [], [], builtin=True))
    managers.append(Manager("builtin:github-actions", [], [], builtin=True))
    return managers


def load_config_dict(rel):
    try:
        with open(os.path.join(ROOT_DIR, rel), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}


# === File walking ===

def iter_files():
    """Yield repo-relative paths of files the audit scans (git-tracked)."""
    try:
        out = subprocess.run(
            ["git", "-C", ROOT_DIR, "ls-files"],
            capture_output=True, text=True, check=True,
        )
        names = out.stdout.splitlines()
    except (OSError, subprocess.CalledProcessError):
        # Fallback: walk the tree (untracked files included).
        names = []
        for root, dirs, files in os.walk(ROOT_DIR):
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
            for name in files:
                names.append(os.path.relpath(os.path.join(root, name), ROOT_DIR))
    for rel in sorted(names):
        if is_scannable(rel):
            yield rel


def is_containerfile(rel):
    low = os.path.basename(rel).lower()
    return low in ("dockerfile", "containerfile") or \
        low.startswith(("dockerfile.", "containerfile."))


def is_scannable(rel):
    if rel.endswith((".yaml", ".yml")):
        return True
    if os.path.basename(rel) in ("mcp.json", "opencode.json"):
        # npm-pinned MCP server configs (custom.regex managers)
        return True
    return is_containerfile(rel)


def is_workflow(rel):
    return rel.startswith(".github/workflows/") and rel.endswith((".yaml", ".yml"))


# === Pin model ===

class Pin:
    def __init__(self, rel_path, line, kind, key, ref, quoted=False,
                 has_digest=False, tag=None, trailing_tag=None,
                 manual_marker=False, dep_name=None):
        self.rel_path = rel_path
        self.line = line          # 1-based
        # kinds: image | image-repo | arg-image | from | env-version | uses |
        #        rev | cluster-version | version-digest | url | pkg
        self.kind = kind
        self.ref = ref            # full reference string (image ref or version value)
        self.quoted = quoted
        self.has_digest = has_digest
        self.tag = tag
        self.trailing_tag = trailing_tag
        self.manual_marker = manual_marker
        self.dep_name = dep_name

        self.classification = None   # MANAGED / INVISIBLE / UNMANAGED / UNMANAGED-INTENTIONAL
        self.manager = None
        self.datasource = None
        self.versioning = None
        self.policy_violation = None  # set when a renovate comment sits on a manual-CRD pin
        self.flags = []               # REVIEW-class findings (non-fatal)
        self.notes = []

    @property
    def location(self):
        return f"{self.rel_path}:{self.line}"


def split_image_ref(ref):
    """Return (dep_name, tag, digest) for an image reference string."""
    ref = ref.strip().strip("\"'")
    digest = None
    if "@" in ref:
        ref, _, dg = ref.partition("@")
        digest = dg
    tag = None
    if ":" in ref.rsplit("/", 1)[-1]:
        head, _, t = ref.rpartition(":")
        # only treat as tag if what follows the colon has no slash
        if "/" not in t:
            ref, tag = head, t
    return ref, tag, digest


def normalize_dep_name(dep):
    """Normalize a docker depName for policy comparisons."""
    if dep is None:
        return None
    dep = dep.strip().strip("\"'")
    for prefix in ("docker.io/", "library/"):
        if dep.startswith(prefix):
            dep = dep[len(prefix):]
    if "/" not in dep:
        # Docker Hub official images resolve to library/<name>
        if dep in ("node", "ubuntu", "debian", "nginx", "alpine", "redis", "vault"):
            dep = f"library/{dep}"
    return dep


def looks_like_image_ref(value):
    """Heuristic: does a bare YAML value look like an image reference?
    Requires a registry-shaped first segment and a tag or digest -- rejects
    env values like '/credentials/cloud', URLs ('tcp://host:6638'), JSON
    arrays, and bare repo paths."""
    v = value.strip().strip("\"'").rstrip("\\")
    if "/" not in v or "://" in v:
        return False
    head = v.partition("@")[0]
    first = head.split("/", 1)[0]
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*(?::[0-9]+)?", first):
        return False
    # must carry a tag or a digest (a bare repo path is not a pin here)
    return ":" in head.rsplit("/", 1)[-1] or "@" in v


def is_image_key(key):
    """True if a YAML key holds an image reference (image, imageName, ...).
    See IMAGE_KEY_RE for the end-anchoring rationale."""
    return bool(IMAGE_KEY_RE.search(key)) and key.lower() != "imagepullpolicy"


def make_image_pin(rel, lineno, ref, key, kind, manual_marker=False,
                   quoted=False, trailing_tag=None):
    """Pin whose ref is an image reference: dep_name = repo path."""
    dep, tag, digest = split_image_ref(ref)
    return Pin(rel, lineno, kind, key, ref, quoted=quoted,
               has_digest=digest is not None, tag=tag,
               trailing_tag=trailing_tag, manual_marker=manual_marker,
               dep_name=dep)


def make_env_pin(rel, lineno, value, key, manual_marker=False):
    """ENV/ARG NAME_VERSION=value pin (containerfile)."""
    return Pin(rel, lineno, "env-version", key, value.rstrip("\\"),
               manual_marker=manual_marker,
               dep_name=os.path.basename(rel) + " ENV pin")


def split_trailing_comment(ref):
    """Split a trailing '# comment' off a value (argocd digest shape)."""
    if "#" not in ref:
        return ref, None
    ref_part, _, comment = ref.partition("#")
    return ref_part.strip(), comment.strip() or None


def manual_crd_rationale(dep):
    """(dict key, rationale) if dep matches a manual-CRD pin, else None."""
    if not dep:
        return None
    norm = normalize_dep_name(dep)
    for crd_dep, rationale in MANUAL_CRD_DEPNAMES.items():
        if norm == normalize_dep_name(crd_dep):
            return crd_dep, rationale
    return None


# === Pin extraction ===

def extract_pins(rel, lines):
    """Find every pin line in a file (image refs, version pins, uses refs)."""
    containerfile = is_containerfile(rel)
    workflow = is_workflow(rel)
    stage_aliases = _stage_aliases(lines) if containerfile else set()
    pins = []
    for i, raw in enumerate(lines):
        line = raw.rstrip("\n")
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        manual = has_manual_marker(lines, i)
        if containerfile:
            _containerfile_pins(rel, lines, i, line, manual, stage_aliases, pins)
            continue
        if workflow:
            _workflow_pins(rel, i, line, manual, pins)
            continue
        _yaml_pins(rel, lines, i, line, manual, pins)
    return pins


def _stage_aliases(lines):
    """FROM stage aliases ('FROM base AS builder') -- skipped as pins."""
    aliases = set()
    for line in lines:
        m = re.match(r"^\s*FROM\s+\S+\s+[Aa][Ss]\s+(\S+)", line)
        if m:
            aliases.add(m.group(1).lower())
    return aliases


def _containerfile_pins(rel, lines, i, line, manual, stage_aliases, pins):
    m = FROM_RE.match(line)
    if m:
        ref = m.group("ref").strip("\"'")
        # scratch bases, stage aliases and variable refs are not pins
        if ref.lower() == "scratch" or ref.lower() in stage_aliases or "$" in ref:
            return
        pins.append(make_image_pin(rel, i + 1, ref, "FROM", "from",
                                   manual_marker=manual))
        return
    m = ENV_VERSION_RE.match(line)
    if m:
        pins.append(make_env_pin(rel, i + 1, m.group("value"), "ENV/ARG",
                                 manual_marker=manual))
        return
    # Indented continuation line inside an 'ENV \' block: only treated as a
    # pin when a renovate comment anchors to it (the manager regexes require
    # that; uncommented shell variables inside RUN blocks are not image pins).
    if ENV_CONT_RE.match(line) and has_renovate_comment_above(lines, i, window=3):
        m = re.match(r"^\s*[A-Z][A-Z0-9_]*_VERSION=(?P<value>\S+)", line)
        pins.append(make_env_pin(rel, i + 1, m.group("value"), "ENV cont",
                                 manual_marker=manual))


def _workflow_pins(rel, i, line, manual, pins):
    m = USES_RE.match(line)
    if m:
        ref = m.group("ref")
        pin = Pin(rel, i + 1, "uses", "uses", ref, manual_marker=manual)
        pin.dep_name = ref.partition("@")[0]
        pins.append(pin)


def _yaml_pins(rel, lines, i, line, manual, pins):
    lineno = i + 1
    m = ARG_IMAGE_RE.match(line)
    if m:
        pins.append(make_image_pin(rel, lineno, m.group("ref"),
                                   "--*-image=", "arg-image",
                                   manual_marker=manual))
        return
    m = YAML_KEY_RE.match(line)
    if not m:
        return
    key, value = m.group("key"), m.group("value")
    # image-ish keys (image, solverImage, imageName, ...) -- but not
    # imagePullPolicy
    if is_image_key(key):
        pin = _yaml_image_pin(rel, lines, i, lineno, key, value, manual)
        if pin is not None:
            pins.append(pin)
        return
    # Tekton task param defaults: 'default: <image-ref>' under tekton/tasks
    # is an image pin (steps consume it via $(params.NAME); the param default
    # is the effective pin). The generic *.yaml manager anchors to it through
    # the '# renovate:' comment above (task image-param class).
    if (key == "default" and rel.startswith("tekton/tasks/")
            and looks_like_image_ref(value)):
        quoted = (value.startswith(('"', "'")) and value.endswith(('"', "'"))
                  and len(value) >= 2)
        pins.append(make_image_pin(rel, lineno, value, key, "image",
                                   manual_marker=manual, quoted=quoted))
        return
    # 'value:' keys holding image references (ODS RELATED_IMAGE_* subs)
    if key == "value" and looks_like_image_ref(value):
        pins.append(make_image_pin(rel, lineno, value, key, "image",
                                   manual_marker=manual))
        return
    if key == "version" and value.startswith("sha256:"):
        ref, trailing = split_trailing_comment(value)
        _, _, digest = split_image_ref(ref)
        pins.append(Pin(rel, lineno, "version-digest", key, value,
                        has_digest=digest is not None, trailing_tag=trailing,
                        manual_marker=manual))
        return
    if key == "rev":
        pins.append(Pin(rel, lineno, "rev", key, value, manual_marker=manual))
        return
    if key == "clusterVersion":
        pins.append(Pin(rel, lineno, "cluster-version", key, value,
                        manual_marker=manual))
        return
    if key.endswith("_version") and value:
        pins.append(Pin(rel, lineno, "url", key, value,
                        tag=value.strip("\"'"), manual_marker=manual))
        return
    if key in ("url", "name") and value.strip("\"'").startswith("http"):
        # download-URL pins only matter when a renovate comment anchors
        # to them; skip uncommented ones (gpgkey etc. are not pins).
        if has_renovate_comment_above(lines, i, window=12):
            pins.append(Pin(rel, lineno, "url", key, value.strip("\"'"),
                            manual_marker=manual))
    # list items (ansible package/pypi/url lists): only relevant when a
    # renovate comment anchors to them; handled via the comment pass.


def _yaml_image_pin(rel, lines, i, lineno, key, value, manual):
    """Pin for an image-ish key: same-line value, a 'repository:' follower
    (VMCluster image.repository shape), or a bare/quoted value on following
    lines (possibly backslash-continued)."""
    if value:
        effective = value
        eff_lineno = lineno
    else:
        # value on a following line. CRD schema 'image:' keys are followed
        # by description:/type: etc. and are correctly skipped.
        nxt = next_code_line(lines, i)
        if nxt is None:
            return None
        nline = nxt[1].strip()
        mrepo = re.match(r"^(?:-\s+)?repository:\s*(?P<ref>\S+)", nline)
        if mrepo:
            # Pin.ref keeps the whole 'repository: ...' line; dep/tag/digest
            # come from the ref alone.
            ref = mrepo.group("ref").strip("\"'")
            dep, tag, digest = split_image_ref(ref)
            return Pin(rel, lineno, "image-repo", "image.repository", nline,
                       has_digest=digest is not None, tag=tag,
                       manual_marker=manual, dep_name=dep)
        if not looks_like_bare_value(nline):
            return None
        # join backslash continuations ("image: \n  \"repo:tag@sha256:...\")
        effective = nline
        eff_lineno = nxt[0] + 1
        j = nxt[0]
        while effective.endswith("\\") and j + 1 < len(lines):
            j += 1
            cont = lines[j].strip()
            if not cont or cont.startswith("#"):
                break
            effective = effective[:-1] + cont
    quoted = (effective.startswith(('"', "'")) and effective.endswith(('"', "'"))
              and len(effective) >= 2)
    # trailing '# tag' comment (argocd digest shape)
    ref, trailing = split_trailing_comment(effective.strip("\"'"))
    dep, tag, digest = split_image_ref(ref)
    pin = Pin(rel, eff_lineno, "image", key, effective, quoted=quoted,
              has_digest=digest is not None, tag=tag, trailing_tag=trailing,
              manual_marker=manual, dep_name=dep)
    if eff_lineno != lineno:
        pin.line = lineno  # report the 'image:' key line
    return pin


def looks_like_bare_value(text):
    """A bare value line under an 'image:' key: no spaces, contains '/'.
    Rejects CRD-schema followers (description:/type:/properties:)."""
    v = text.strip().strip("\"'").rstrip("\\")
    return "/" in v and " " not in v


def comment_above(lines, idx, window, is_target):
    """True if a comment within `window` lines above idx matches is_target
    (blank lines skipped; scanning stops at the first non-comment line)."""
    for j in range(idx - 1, max(idx - window, -1), -1):
        raw = lines[j]
        s = raw.strip()
        if not s:
            continue
        if s.startswith("#"):
            if is_target(raw, s):
                return True
            continue
        return False
    return False


def has_manual_marker(lines, idx):
    """True if a comment line above idx (within 3) says 'manual pin'."""
    return comment_above(lines, idx, 3,
                         lambda raw, s: "manual pin" in s.lower())


def has_renovate_comment_above(lines, idx, window=12):
    """True if a '# renovate:' comment sits above idx (comments/blanks only
    in between)."""
    return comment_above(lines, idx, window,
                         lambda raw, s: bool(VALID_COMMENT_RE.match(raw)))


def next_code_line(lines, idx, window=12):
    """Next non-empty, non-comment line after idx (within window lines)."""
    for j in range(idx + 1, min(idx + 1 + window, len(lines))):
        s = lines[j].strip()
        if not s:
            continue
        if s.startswith("#"):
            continue
        return (j, lines[j])
    return None


def line_of(content, offset):
    return content.count("\n", 0, offset) + 1


# === Manager matching ===

def run_managers(managers, rel, content, lines):
    """Return list of (manager, match) for every manager regex match."""
    results = []
    for mgr in managers:
        if mgr.builtin:
            continue
        if not mgr.applies_to(rel):
            continue
        for pattern in mgr.match_strings:
            for m in pattern.finditer(content):
                results.append((mgr, m))
    return results


# === Main audit ===

class Audit:
    def __init__(self):
        self.pins = []          # all Pin objects
        self.invisible = []     # (location, reason, pin_or_none)
        self.policy_violations = []
        self.warnings = []      # inert comments etc.

    def add_pin(self, pin):
        self.pins.append(pin)

    def add_invisible(self, location, reason, pin=None):
        self.invisible.append((location, reason, pin))


def content_of(rel):
    with open(os.path.join(ROOT_DIR, rel), encoding="utf-8", errors="replace") as fh:
        return fh.read()


def audit_file(rel, managers, audit):
    try:
        content = content_of(rel)
    except OSError:
        return
    lines = content.splitlines(keepends=True)
    bare = [l.rstrip("\n") for l in lines]

    pins = extract_pins(rel, bare)
    for p in pins:
        audit.add_pin(p)
    matches = run_managers(managers, rel, content, bare)

    builtin_lines = {p.line for p in pins if builtin_manager_for(rel, p.kind)}
    pins_by_line = {p.line: p for p in pins}

    # ---- comment pass: renovate comments and the manager matches they own --
    for i, raw in enumerate(bare):
        if not VALID_COMMENT_RE.match(raw):
            continue
        here = [(mgr, m) for mgr, m in matches
                if line_of(content, m.start()) == i + 1]
        if here:
            _anchored_comment(rel, bare, content, i + 1, here,
                              pins_by_line, audit)
        else:
            _unanchored_comment(rel, bare, i, pins_by_line, builtin_lines, audit)

    # ---- uncommented pins: built-in coverage + unmanaged classification ----
    for pin in pins:
        if pin.classification in ("MANAGED", "INVISIBLE"):
            continue
        if pin.line in builtin_lines:
            pin.classification = "MANAGED"
            pin.manager = builtin_manager_for(rel, pin.kind)
            if pin.manager and "dockerfile" in pin.manager:
                pin.dep_name = pin.dep_name or split_image_ref(pin.ref)[0]
            flag_pin(audit, pin, comment=None)
            continue
        classify_unmanaged(audit, pin)

    # ---- pass 3: manager matches that don't anchor to a renovate comment --
    # (npm package pins in mcp.json/opencode.json, pre-commit rev regex)
    _unanchored_matches(rel, bare, content, matches, pins_by_line, audit)


def builtin_manager_for(rel, kind):
    """Built-in manager covering a pin kind in this file, or None."""
    if is_containerfile(rel) and kind == "from":
        return "builtin:dockerfile"
    if is_workflow(rel) and kind == "uses":
        return "builtin:github-actions"
    if rel == ".pre-commit-config.yaml" and kind == "rev":
        return "builtin:pre-commit"
    return None


def _anchored_comment(rel, bare, content, comment_lineno, here,
                      pins_by_line, audit):
    """A renovate comment with manager regex match(es): validate anchoring
    and extract dep metadata."""
    explained = False
    for mgr, m in here:
        cv_line = line_of(content, m.start("currentValue"))
        key, key_line_ok = anchored_key_valid(rel, bare, cv_line, mgr)
        if not key_line_ok:
            continue
        pin = pins_by_line.get(cv_line)
        explained = True
        if pin is None:
            # regex matched something pin-shaped that extract_pins missed
            pin = pin_from_line(rel, cv_line, bare[cv_line - 1]) if \
                1 <= cv_line <= len(bare) else None
            if pin is None:
                pin = Pin(rel, cv_line, "pkg", "?", m.group("currentValue"))
            audit.add_pin(pin)
            pins_by_line[cv_line] = pin
        classify_managed_pin(audit, pin, mgr, m, bare)
    if not explained:
        audit.add_invisible(
            f"{rel}:{comment_lineno}",
            "renovate comment matched a manager regex but anchored to a "
            "non-pin key (misanchored -- sable-dns class)",
        )


def _unanchored_comment(rel, bare, i, pins_by_line, builtin_lines, audit):
    """A renovate comment with no manager regex match: decide INVISIBLE vs
    out-of-scope/inert by what it sits above."""
    comment_lineno = i + 1
    target = next_code_line(bare, i)
    if target is not None:
        tline, ttext = target[0] + 1, target[1]
        pin = pins_by_line.get(tline)
        if pin is not None and tline in builtin_lines:
            # Built-in manager covers the pin natively; the comment is
            # redundant documentation (e.g. above a FROM line).
            audit.warnings.append(
                f"{rel}:{comment_lineno}: renovate comment above a "
                f"built-in-managed pin (line {tline}) -- redundant "
                f"documentation, harmless"
            )
            return
        kind = pin.kind if pin is not None else guess_kind(ttext, is_containerfile(rel))
        if kind is not None:
            if kind in IMAGE_SCOPE_KINDS:
                audit.add_invisible(
                    f"{rel}:{comment_lineno}",
                    f"renovate comment does not parse/anchor to the pin below "
                    f"(line {tline}: {ttext.strip()[:60]!r}) -- renovate cannot see it",
                )
                if pin is not None:
                    pin.classification = "INVISIBLE"
                return
            # Non-image pin (ansible package version, binary download
            # URL): outside the image audit -- stale comment, not a
            # CI-gating finding.
            audit.warnings.append(
                f"{rel}:{comment_lineno}: renovate comment above an "
                f"out-of-scope pin (line {tline}, kind {kind}) -- no "
                f"manager parses it; ansible package/binary pins are "
                f"outside the image audit"
            )
            return
    # inert comment: anchors to nothing pin-like (COPY, package lists)
    audit.warnings.append(
        f"{rel}:{comment_lineno}: inert renovate comment -- no manager "
        f"matchStrings and no pin below (out of image-audit scope?)"
    )


def _unanchored_matches(rel, bare, content, matches, pins_by_line, audit):
    """Manager matches that don't anchor to a renovate comment (npm package
    pins in mcp.json/opencode.json, pre-commit rev regex)."""
    created_lines = set()
    for mgr, m in matches:
        if mgr.builtin:
            continue
        if m.start() < len(content) and content[m.start()] == "#":
            continue  # comment-anchored; handled above
        cv_line = line_of(content, m.start("currentValue"))
        if cv_line in pins_by_line or cv_line in created_lines:
            continue
        pin = pin_from_line(rel, cv_line, bare[cv_line - 1]) if \
            1 <= cv_line <= len(bare) else None
        if pin is None:
            pin = Pin(rel, cv_line, "pkg", "?", m.group("currentValue"))
        groups = m.groupdict()
        pin.dep_name = pin.dep_name or groups.get("depName")
        ds_tpl = (mgr.datasource_template or "").strip()
        pin.datasource = groups.get("datasource") or \
            (ds_tpl if ds_tpl and "{{" not in ds_tpl else None)
        pin.classification = "MANAGED"
        pin.manager = mgr.name
        audit.add_pin(pin)
        created_lines.add(cv_line)
        flag_pin(audit, pin, comment=m)


def pin_from_line(rel, lineno, line):
    """Build a Pin from a raw line (for regex matches extract_pins missed)."""
    # ENV/ARG continuation: NAME_VERSION=value (possibly trailing backslash)
    m = re.match(r"^\s*[A-Z][A-Z0-9_]*_VERSION=(?P<value>\S+)", line)
    if m:
        return make_env_pin(rel, lineno, m.group("value"), "ENV cont")
    m = ENV_VERSION_RE.match(line)
    if m:
        return make_env_pin(rel, lineno, m.group("value"), "ENV/ARG")
    m = FROM_RE.match(line)
    if m:
        return make_image_pin(rel, lineno, m.group("ref").strip("\"'"),
                              "FROM", "from")
    m = ARG_IMAGE_RE.match(line)
    if m:
        return make_image_pin(rel, lineno, m.group("ref"),
                              "--*-image=", "arg-image")
    m = YAML_KEY_RE.match(line)
    if m:
        key, value = m.group("key"), m.group("value")
        if is_image_key(key):
            return make_image_pin(rel, lineno, value, key, "image")
        if key == "value" and looks_like_image_ref(value):
            return make_image_pin(rel, lineno, value, key, "image")
        if key in ("url", "name"):
            return Pin(rel, lineno, "url", key, value.strip("\"'"))
        if key in ("version", "rev", "clusterVersion"):
            kind = {"version": "version-digest", "rev": "rev",
                    "clusterVersion": "cluster-version"}[key]
            return Pin(rel, lineno, kind, key, value)
    return None


def guess_kind(text, containerfile=False):
    """Pin kind of a raw line, or None when it is not pin-like. Used for
    comment targets extract_pins did not turn into Pin objects."""
    if containerfile and FROM_RE.match(text):
        return "from"
    if ENV_VERSION_RE.match(text) or ENV_CONT_RE.match(text):
        return "env-version"
    if ARG_IMAGE_RE.match(text):
        return "arg-image"
    m = YAML_KEY_RE.match(text)
    if not m:
        return None
    key, value = m.group("key"), m.group("value")
    if is_image_key(key):
        return "image"
    if key == "version" and value.startswith("sha256:"):
        return "version-digest"
    if key == "rev":
        return "rev"
    if key == "clusterVersion":
        return "cluster-version"
    if key == "value" and looks_like_image_ref(value):
        return "image"
    if key.endswith("_version") or key == "url":
        return "url"
    return None


def anchored_key_valid(rel_path, bare_lines, cv_lineno, mgr):
    """Check the key the regex anchored to is a legitimate pin key for mgr."""
    if cv_lineno < 1 or cv_lineno > len(bare_lines):
        return None, False
    line = bare_lines[cv_lineno - 1]
    m = YAML_KEY_RE.match(line)
    key = m.group("key") if m else None
    value = m.group("value") if m else ""

    name = mgr.name
    if "config.json#1" in name or "generic" in name.lower():
        # generic *.yaml manager: image-ish keys, version-ish keys, and
        # _version keys (ansible vars -- the manager parses quoted values
        # since the "? tolerance fix). Any other anchored key (url, command,
        # apiVersion, ...) is a spurious anchor -- misanchored (sable-dns).
        if key and (is_image_key(key) or
                    key in ("version", "rev", "value", "clusterVersion") or
                    key.endswith("_version")):
            return key, True
        # tekton task param defaults: 'default: <image-ref>' under
        # tekton/tasks is the image pin the generic manager anchors to.
        if (key == "default" and rel_path.startswith("tekton/tasks/")
                and looks_like_image_ref(value)):
            return key, True
        return key, False
    if "Ansible get_url" in name or "ansible" in name.lower():
        # url:/name:/list-item/_version:/ENV-ARG shapes
        if re.match(r"^\s*(?:-\s+)?(?:url:|name:|\w+_version:|[A-Z][A-Z0-9_]*=|- )", line):
            return key, True
        # FROM/ENV lines in containerfiles handled by their own matchStrings
        if re.match(r"^\s*(?:FROM|ENV|ARG)\b", line):
            return key if key else "ENV/ARG", True
        return key, False
    if "kustomize" in name.lower():
        return ("KUSTOMIZE_VERSION" if "KUSTOMIZE_VERSION=" in line else key,
                "KUSTOMIZE_VERSION=" in line)
    if "vm-cluster" in name:
        return key, key == "clusterVersion"
    if "pre-commit" in name and "builtin" not in name:
        return key, key == "rev"
    if "SHA256 digests" in name or "argocd" in name.lower():
        return key, bool(key) and re.match(r"^\s*(?:-\s+)?[\w.\-]+:\s+sha256:", line) is not None
    if "npm packages pinned via npx" in name or "MCP" in name:
        return key, True  # json pins: the match itself is the pin
    # Unknown custom manager: accept any anchored key:value line.
    return key, key is not None


def classify_managed_pin(audit, pin, mgr, m, bare_lines):
    """A manager regex matched and anchored correctly: classify + flag.
    The last valid match wins (flags reset), so a dedicated manager
    overrides a garbage extraction by the generic one."""
    pin.classification = "MANAGED"
    pin.manager = mgr.name
    pin.flags = []
    pin.policy_violation = None

    groups = m.groupdict()
    pin.datasource = groups.get("datasource")
    pin.versioning = groups.get("versioning")
    dep_name = groups.get("depName")
    ds_tpl = (mgr.dep_name_template or "").strip()
    if ds_tpl and "{{" not in ds_tpl:
        pin.dep_name = ds_tpl
    else:
        pin.dep_name = dep_name or pin.dep_name

    # digest-only pins: the regex cannot fabricate a version
    current_digest = groups.get("currentDigest")
    current_value = (groups.get("currentValue") or "").strip("\"'")
    img_dep = split_image_ref(pin.ref)[0] if pin.kind in ("image", "from", "arg-image") else None
    if current_digest and not pin.trailing_tag:
        reason = None
        if not current_value:
            reason = ("digest-only pin: regex cannot extract a version -- add "
                      "a tag (keep the digest) so renovate can see the pin")
        elif img_dep and current_value == img_dep:
            # currentValue collapsed to the repo path (digest-only under the hood)
            reason = ("digest-only pin: currentValue collapsed to the image "
                      "repo path -- add a tag (keep the digest) so renovate "
                      "can see the pin")
        if reason:
            pin.classification = "INVISIBLE"
            audit.add_invisible(pin.location, reason, pin=pin)
            return

    flag_pin(audit, pin, comment=m)


def flag_pin(audit, pin, comment):
    """Attach REVIEW-class flags (non-fatal) to a managed pin. Check order
    fixes the order in pin.flags (the TSV joins them with '; ')."""
    _flag_versioning(pin)
    _flag_tag(pin, pin.tag or comment_cv(comment))
    _flag_metadata(pin, comment)
    _flag_policy(audit, pin)


def comment_cv(comment):
    """currentValue capture of a manager match, or None."""
    if comment and "currentValue" in (comment.groupdict() or {}):
        return comment.group("currentValue")
    return None


def _flag_versioning(pin):
    if not pin.versioning:
        return
    ds = pin.datasource or "docker"
    allowed = DEFAULT_VERSIONING.get(ds, set()) | ALLOWED_VERSIONING
    if pin.versioning in allowed:
        return
    if pin.versioning.startswith("regex:"):
        pin.flags.append(
            "custom versioning=regex: -- regex versioning overrides "
            "isCompatible(); capture groups must match EXACTLY between "
            "current and candidate (searxng #1068 silent-skip class)")
        hash_caps = hash_captures(pin.versioning, pin_current_value(pin))
        if hash_caps:
            pin.flags.append(
                "versioning regex captures per-build hash group(s) "
                f"{hash_caps} -- ALL updates silently blocked")
    else:
        pin.flags.append(f"custom versioning={pin.versioning!r} -- human review")


def _flag_tag(pin, tag):
    if not tag:
        return
    # moving hash suffix under default docker versioning
    if not pin.versioning and HASH_SUFFIX_RE.search(tag):
        pin.flags.append(
            f"tag {tag!r} ends in a per-build hash; docker default "
            f"versioning requires exact suffix equality in isCompatible -- "
            f"this pin can never auto-update (use versioning=loose)")
    # flavor-variant / prerelease tags -> review class
    if FLAVOR_TAG_RE.search(tag) or PRERELEASE_RE.search(tag):
        pin.flags.append(f"flavor/prerelease tag {tag!r} -- review before merge")
    # floating tags
    if tag.lower() in FLOATING_TAGS:
        pin.flags.append(f"mutable/floating tag {tag!r} -- renovate cannot propose updates")


def _flag_metadata(pin, comment):
    # depName vs image reference mismatch (docker image pins only)
    if pin.kind in ("image", "from", "arg-image") and pin.datasource in (None, "docker"):
        img_dep = split_image_ref(pin.ref)[0]
        comment_dep = pin.dep_name
        if comment_dep and normalize_dep_name(comment_dep) != normalize_dep_name(img_dep):
            pin.flags.append(
                f"depName {comment_dep!r} != image ref {img_dep!r} -- docker "
                f"lookup will hit the wrong repo (pr-agent #1070 class)")
    # unknown datasource without custom mapping
    if pin.datasource and pin.datasource not in KNOWN_DATASOURCES:
        pin.flags.append(
            f"datasource={pin.datasource!r} is not a Renovate datasource and "
            f"no customDatasources mapping exists -- inert")
    # implausible currentValue
    cv = comment_cv(comment) or ""
    if (cv and not re.search(r"\d", cv)) or (cv and BARE_HASH_RE.match(cv)):
        pin.flags.append(f"extracted currentValue {cv!r} does not look like a "
                         f"version -- extraction is likely wrong")
    # manual-pin markers that built-in managers ignore
    if pin.manual_marker and pin.manager and "dockerfile" in pin.manager:
        pin.flags.append(
            "marked '# manual pin:' but the built-in dockerfile manager tracks "
            "this FROM and may propose updates -- enforce with a packageRule "
            "(matchPackageNames + enabled: false) if the marker must be binding")


def _flag_policy(audit, pin):
    """Policy: renovate comment on a manual-CRD (operator-itself) pin."""
    check_dep = pin.dep_name
    if not check_dep and pin.kind in ("image", "from", "arg-image"):
        check_dep = split_image_ref(pin.ref)[0]
    match = manual_crd_rationale(check_dep)
    if match:
        crd_dep, rationale = match
        pin.policy_violation = f"{crd_dep}: {rationale}"
        msg = (f"{pin.location}: renovate comment on manual-CRD pin "
               f"{crd_dep} -- policy: CRD-coupled images carry no "
               f"renovate comment ({rationale})")
        if msg not in audit.policy_violations:
            audit.policy_violations.append(msg)
    elif check_dep and OPERATOR_HEURISTIC_RE.search(check_dep):
        pin.flags.append(
            "operator-ish image (name heuristic) -- CRD-coupled class; policy "
            "reserves renovate comments for non-operator apps (argocd instance "
            "vs stackrox-operator are the reference cases) -- review before "
            "managing")


def pin_current_value(pin):
    return pin.tag or pin.ref


def hash_captures(versioning_regex, current_value):
    """If versioning=regex:... captures a per-build-hash-looking group, return
    the group names."""
    m = re.match(r"regex:(.*)$", versioning_regex, re.DOTALL)
    if not m or not current_value:
        return []
    try:
        found = to_python_regex(m.group(1)).search(current_value)
    except re.error:
        return []
    if not found:
        return []
    return [name for name, val in (found.groupdict() or {}).items()
            if val and re.fullmatch(r"[0-9a-f]{7,40}", val)]


# UNMANAGED-INTENTIONAL rules, in priority order: first match wins. Each
# rule is (predicate, note); a pin reaches classify_unmanaged with at most
# one note (every rule returns immediately), so note order is stable.
_U_I_RULES = (
    # Non-image pins (ansible package versions, binary download URLs, npm
    # package lists) are outside the image audit -- managed by their own
    # tooling (dnf/get_url/npm), never by renovate.
    (lambda p, d, t: p.kind in ("url", "pkg"),
     lambda p, d, t: "out of image-audit scope (ansible package/binary pin)"),
    (lambda p, d, t: manual_crd_rationale(d) is not None,
     lambda p, d, t: f"manual-CRD: {manual_crd_rationale(d)[1]}"),
    (lambda p, d, t: p.manual_marker,
     lambda p, d, t: "marked '# manual pin:'"),
    (lambda p, d, t: t and t.lower() in FLOATING_TAGS,
     lambda p, d, t: f"mutable/floating tag {t!r}"),
    (lambda p, d, t: p.has_digest and not t and not p.trailing_tag,
     lambda p, d, t: "digest-only pin (no tag for renovate to track)"),
    (lambda p, d, t: p.kind in ("image", "image-repo", "from", "arg-image")
     and not t and not p.has_digest and not p.trailing_tag,
     lambda p, d, t: "repo-only reference (no tag/digest; version managed "
                     "elsewhere or implicit)"),
    (lambda p, d, t: p.rel_path.startswith(KEEP_PATH_PREFIXES),
     lambda p, d, t: "deliberate keep (do-not-touch area)"),
)


def classify_unmanaged(audit, pin):
    """No manager matched: decide UNMANAGED-INTENTIONAL vs UNMANAGED."""
    dep, tag = pin.dep_name, pin.tag
    if pin.kind in ("image", "image-repo", "from", "arg-image"):
        dep, tag, _digest = split_image_ref(pin.ref)
    for predicate, note in _U_I_RULES:
        if predicate(pin, dep, tag):
            pin.classification = "UNMANAGED-INTENTIONAL"
            pin.manager = None  # unmanaged pins are never manager-assigned
            pin.notes.append(note(pin, dep, tag))
            return
    if dep and OPERATOR_HEURISTIC_RE.search(dep):
        # uncertain operator-class: candidate, but REVIEW before managing
        pin.classification = "UNMANAGED"
        pin.notes.append("operator-ish (name heuristic) -- CRD-coupled class; "
                         "verify before adding a renovate comment")
        return
    pin.classification = "UNMANAGED"


# === Output ===

UPDATE_CLASS_REVIEW_FLAGS = (
    "custom versioning", "per-build hash", "flavor/prerelease", "mutable/floating",
    "depName", "does not look like a version", "never auto-update", "manual pin",
    "operator-ish",
)

# note prefix -> update class, for UNMANAGED-INTENTIONAL pins
_U_INTENTIONAL_CLASSES = (
    ("manual-CRD", "manual-CRD"),
    ("marked", "manual pin"),
    ("mutable/floating", "floating tag"),
    ("digest-only", "digest-only"),
    ("repo-only", "repo-only"),
    ("deliberate keep", "deliberate keep"),
    ("out of image-audit", "out of scope"),
)


def update_class(pin):
    """auto-safe / review / manual-CRD / fix for the README inventory."""
    if pin.classification == "UNMANAGED-INTENTIONAL":
        for note in pin.notes:
            for prefix, cls in _U_INTENTIONAL_CLASSES:
                if note.startswith(prefix):
                    return cls
        return "—"
    if pin.classification == "UNMANAGED":
        # candidate: the class it would get if it were managed
        if any(n.startswith("operator-ish") for n in pin.notes):
            return "review"
        tag = pin.tag
        if tag and (FLAVOR_TAG_RE.search(tag) or PRERELEASE_RE.search(tag)
                    or HASH_SUFFIX_RE.search(tag)):
            return "review"
        return "auto-safe"
    if pin.classification == "INVISIBLE":
        return "fix"
    # MANAGED
    if pin.policy_violation:
        return "manual-CRD"
    if any(any(s in f for s in UPDATE_CLASS_REVIEW_FLAGS) for f in pin.flags):
        return "review"
    return "auto-safe"


def classification_counts(audit):
    counts = {}
    for pin in audit.pins:
        counts[pin.classification] = counts.get(pin.classification, 0) + 1
    return counts


def display_dep(pin, default=""):
    """depName for reports: the comment/template depName, else the image
    repo path for image pins."""
    return pin.dep_name or (split_image_ref(pin.ref)[0]
                            if pin.kind in ("image", "from", "arg-image")
                            else default)


def sort_key(pin):
    return (pin.classification or "", pin.rel_path, pin.line)


def report_text(audit, verify_failures):
    out = ["Renovate pin audit",
           f"  pins scanned:          {len(audit.pins)}"]
    counts = classification_counts(audit)
    for cls in ("MANAGED", "INVISIBLE", "UNMANAGED-INTENTIONAL", "UNMANAGED"):
        out.append(f"  {cls + ':':21s} {counts.get(cls, 0)}")
    out.append(f"  policy violations:     {len(audit.policy_violations)}")
    out.append(f"  warnings (inert):      {len(audit.warnings)}")
    if verify_failures is not None:
        out.append(f"  unresolvable depNames: {verify_failures}")

    def section(title):
        out.append("")
        out.append(title)

    section("INVISIBLE (fatal -- renovate cannot see these pins):")
    for loc, reason, _ in audit.invisible:
        out.append(f"  {loc}: {reason}")

    section("Policy violations (renovate comment on manual-CRD pin):")
    for v in audit.policy_violations:
        out.append(f"  {v}")

    section("REVIEW flags (non-fatal):")
    for pin in sorted(audit.pins, key=sort_key):
        for f in pin.flags:
            out.append(f"  {pin.location}: {f}")

    section("Warnings (inert renovate comments):")
    for w in audit.warnings:
        out.append(f"  {w}")

    section("UNMANAGED candidates (no comment, not policy-exempt):")
    for pin in sorted((p for p in audit.pins if p.classification == "UNMANAGED"),
                      key=sort_key):
        out.append(f"  {pin.location}: {display_dep(pin)}")

    return "\n".join(out)


def report_tsv(audit):
    rows = ["classification\tlocation\tdepName\tmanager\tupdate_class\tflags"]
    for pin in sorted(audit.pins, key=sort_key):
        rows.append("\t".join([
            pin.classification or "",
            pin.location,
            display_dep(pin) or "",
            pin.manager or "",
            update_class(pin),
            "; ".join(pin.flags),
        ]))
    for loc, reason, _ in audit.invisible:
        rows.append(f"INVISIBLE\t{loc}\t\t\t\t{reason}")
    for v in audit.policy_violations:
        rows.append(f"POLICY\t{v}\t\t\t\t")
    return "\n".join(rows)


# === README generation ===

def pad_table(rows):
    """Pad a markdown table's columns to equal width (prettier-compatible,
    so --update-readme output passes the prettier lint unchanged)."""
    parsed = [[c.strip() for c in row.strip().strip("|").split("|")]
              for row in rows]
    widths = [max(len(r[i]) for r in parsed) for i in range(len(parsed[0]))]
    out = []
    for ri, cells in enumerate(parsed):
        if ri == 1:
            out.append("| " + " | ".join("-" * w for w in widths) + " |")
        else:
            out.append("| " + " | ".join(c.ljust(w) for c, w in zip(cells, widths)) + " |")
    return out


def render_readme_section(audit):
    counts = classification_counts(audit)

    out = [README_MARKER, "", "## Pin Inventory", "",
           "Generated by `kubernetes/renovate/scripts/audit_renovate_images.py` "
           "-- do not edit by hand; regenerate with `--update-readme`.",
           "",
           "Every image/version pin in the repo is classified against the "
           "Renovate managers configured in "
           "`kubernetes/renovate/base/config.json` (in-cluster) and "
           "`renovate.json` (repo root):",
           "",
           "- **MANAGED** -- a manager parses the pin and the `# renovate:` "
           "comment anchors to it correctly (or a built-in manager covers it "
           "natively).",
           "- **INVISIBLE** -- a `# renovate:` comment exists but no manager "
           "can extract a version from it (the silent-skip bug class). The "
           "audit script exits non-zero on these.",
           "- **UNMANAGED-INTENTIONAL** -- deliberately not managed: manual-CRD "
           "operator/controller pins (no renovate comment by policy), mutable "
           "tags, digest-only pins, repo-only references, `# manual pin:` "
           "markers, do-not-touch areas.",
           "- **UNMANAGED** -- no comment; candidate for management.",
           "",
           "Update classes: **auto-safe** (straightforward app/sidecar/plugin "
           "bumps), **review** (flavor variants, prereleases, custom "
           "versioning, moving-hash tags, depName mismatches), **manual-CRD** "
           "(image bumps require coordinated CRD/schema regeneration -- "
           "renovate must not bump these alone; they carry no renovate comment "
           "by policy).",
           "",
           ]
    class_table = ["| Class | Count |", "| --- | --- |"]
    for cls in ("MANAGED", "INVISIBLE", "UNMANAGED-INTENTIONAL", "UNMANAGED"):
        class_table.append(f"| {cls} | {counts.get(cls, 0)} |")
    class_table.append(f"| Policy violations (comment on manual-CRD pin) | "
                       f"{len(audit.policy_violations)} |")
    out.extend(pad_table(class_table))

    def table(title, pins, note=None):
        out.append("")
        out.append(f"### {title}")
        out.append("")
        if note:
            out.append(note)
            out.append("")
        rows = ["| depName | File | Update class |", "| --- | --- | --- |"]
        for pin in sorted(pins, key=lambda p: ((p.dep_name or "").lower(), p.rel_path)):
            rows.append(f"| `{display_dep(pin, '—')}` | `{pin.location}` | {update_class(pin)} |")
        out.extend(pad_table(rows))

    managed = [p for p in audit.pins if p.classification == "MANAGED"]
    review = [p for p in managed if update_class(p) == "review"]
    autosafe = [p for p in managed if update_class(p) == "auto-safe"]
    table("Managed (auto-safe)", autosafe)
    table("Managed (review)", review,
          "Each of these carries at least one REVIEW flag (see the audit "
          "output for the reason).")
    invisible = [p for p in audit.pins if p.classification == "INVISIBLE"]
    if invisible:
        table("Invisible (must be fixed)", invisible,
              "These pins carry a `# renovate:` comment that no manager can "
              "parse -- the audit script exits non-zero until they are fixed.")
    unmanaged_int = [p for p in audit.pins if p.classification == "UNMANAGED-INTENTIONAL"]
    table("Unmanaged (intentional)", unmanaged_int,
          "Manual-CRD pins carry no renovate comment by policy; the rationale "
          "is listed in the audit output.")
    unmanaged = [p for p in audit.pins if p.classification == "UNMANAGED"]
    table("Unmanaged (candidates)", unmanaged,
          "No `# renovate:` comment; adding one (with a resolvable depName) "
          "makes the pin renovate-managed.")

    if audit.policy_violations:
        out.append("")
        out.append("### Policy violations")
        out.append("")
        out.append("Renovate comments on manual-CRD pins (to be removed -- "
                   "cleanup in flight, see the policy note in the script "
                   "docstring):")
        out.append("")
        for v in audit.policy_violations:
            out.append(f"- `{v}`")

    out.append("")
    out.append(README_MARKER_END)
    return "\n".join(out)


def github_slug(heading):
    """GitHub-style anchor slug for a heading text."""
    slug = heading.lower()
    slug = re.sub(r"[^a-z0-9 _-]", "", slug)
    return slug.replace(" ", "-")


def refresh_toc(content):
    """(Re)generate the '## Table of Contents' section after the file title,
    per the repo markdown convention (Markdown All in One style)."""
    lines = content.split("\n")
    title_idx = next((i for i, l in enumerate(lines) if l.startswith("# ")), None)
    if title_idx is None:
        return content
    title = lines[title_idx][2:].strip()

    # strip an existing TOC block: consume its list items / blank lines,
    # stop at the next real heading (a '#' line fails the startswith test
    # below, so it is never consumed)
    out, i = [], 0
    while i < len(lines):
        if lines[i].strip() == "## Table of Contents":
            i += 1
            while i < len(lines) and (lines[i].startswith((" ", "\t", "-"))
                                      or not lines[i].strip()):
                i += 1
            continue
        out.append(lines[i])
        i += 1

    headings = [(2 if l.startswith("## ") else 3, l[3:].strip())
                for l in out if l.startswith(("## ", "### "))]
    toc = ["## Table of Contents", "", f"- [{title}](#{github_slug(title)})"]
    toc += [f"{'  ' if lvl == 3 else ''}- [{text}](#{github_slug(text)})"
            for lvl, text in headings]
    toc.append("")

    # insert TOC after the title line; collapse 3+ blank lines (markdownlint MD012)
    result = out[:title_idx + 1] + [""] + toc + out[title_idx + 1:]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(result))


def update_readme(audit):
    try:
        with open(README_PATH, encoding="utf-8") as fh:
            original = fh.read()
    except OSError as exc:
        print(f"ERROR: cannot read {README_PATH}: {exc}", file=sys.stderr)
        return False
    section = render_readme_section(audit)
    if README_MARKER in original and README_MARKER_END in original:
        pre = original.split(README_MARKER)[0]
        post = original.split(README_MARKER_END)[1]
        new = pre + section + post
    else:
        # replace the legacy stale section if present, else append
        if "## Image Audit" in original:
            original = original.split("## Image Audit")[0].rstrip() + "\n"
        new = original.rstrip() + "\n\n" + section + "\n"
    new = refresh_toc(new)
    with open(README_PATH, "w", encoding="utf-8") as fh:
        fh.write(new)
    print(f"Updated {os.path.relpath(README_PATH, ROOT_DIR)}")
    return True


# === Opt-in depName verification (slow mode) ===

def verify_deps(audit):
    """Resolve every docker depName via skopeo (1 request/second, deduped)."""
    if not shutil.which("skopeo"):
        print("WARNING: skopeo not found -- skipping depName verification",
              file=sys.stderr)
        return None
    seen = {}
    for pin in audit.pins:
        if pin.classification not in ("MANAGED", "INVISIBLE"):
            continue
        if pin.datasource not in (None, "docker"):
            continue
        dep = pin.dep_name or split_image_ref(pin.ref)[0]
        if not dep:
            continue
        seen.setdefault(dep, []).append(pin.location)
    failures = 0
    for dep in sorted(seen):
        registry = "docker.io"
        name = dep
        if "/" in dep and ("." in dep.split("/")[0] or ":" in dep.split("/")[0]):
            registry, _, name = dep.partition("/")
        url = f"docker://{registry}/{name}"
        try:
            proc = subprocess.run(["skopeo", "list-tags", url],
                                  capture_output=True, text=True, timeout=60)
            if proc.returncode != 0:
                failures += 1
                print(f"UNRESOLVABLE: {dep} ({url}) -- {proc.stderr.strip()[:120]}",
                      file=sys.stderr)
        except (OSError, subprocess.TimeoutExpired) as exc:
            failures += 1
            print(f"UNRESOLVABLE: {dep} -- {exc}", file=sys.stderr)
        time.sleep(1)  # rate-limit awareness
    return failures


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--format", choices=("text", "tsv"), default="text")
    parser.add_argument("--update-readme", action="store_true",
                        help="regenerate the README pin inventory section")
    parser.add_argument("--verify-deps", action="store_true",
                        help="opt-in slow mode: verify docker depNames resolve "
                             "via skopeo (1 req/s)")
    args = parser.parse_args()

    managers = load_managers()
    audit = Audit()
    for rel in iter_files():
        audit_file(rel, managers, audit)

    verify_failures = verify_deps(audit) if args.verify_deps else None

    if args.format == "tsv":
        print(report_tsv(audit))
    else:
        print(report_text(audit, verify_failures))

    if args.update_readme:
        update_readme(audit)

    if audit.invisible:
        print(f"\nAUDIT FAILED: {len(audit.invisible)} INVISIBLE pin(s) -- "
              f"renovate cannot see them.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
