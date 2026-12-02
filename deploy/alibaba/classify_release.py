#!/usr/bin/env python3
"""Deterministic PolkAudit release classification for PRODUCT vs PLATFORM deploys.

Fail closed: unknown / mixed-forbidden paths never map to PRODUCT.
Never silently upgrades a requested PRODUCT release to PLATFORM.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Iterable


class Bucket(str, Enum):
    PRODUCT = "product"
    PLATFORM = "platform"
    DOCS = "docs"
    UNKNOWN = "unknown"


# Paths that may ship via PRODUCT mode (SAS product services and/or Vercel landing).
_PRODUCT_PREFIXES = (
    "apps/backend/src/",
    "apps/backend/tests/",
    "apps/frontend/",
    "apps/console/",
    "apps/dashboard/",
    "apps/landing/",
)

_PRODUCT_EXACT = {
    "apps/backend/README.md",
    "apps/frontend/package.json",
    "apps/frontend/package-lock.json",
    "apps/frontend/tsconfig.json",
    "apps/frontend/next.config.js",
    "apps/frontend/next.config.mjs",
    "apps/frontend/next.config.ts",
    "apps/console/package.json",
    "apps/console/package-lock.json",
    "apps/console/tsconfig.json",
    "apps/console/next.config.js",
    "apps/console/next.config.mjs",
    "apps/console/next.config.ts",
    "apps/dashboard/package.json",
    "apps/dashboard/package-lock.json",
    "apps/landing/package.json",
    "apps/landing/package-lock.json",
    "apps/landing/tsconfig.json",
    "apps/landing/next.config.js",
    "apps/landing/next.config.mjs",
    "apps/landing/next.config.ts",
}

# Docs-only: no SAS service restart required.
_DOCS_PREFIXES = (
    "docs/",
    "reports/",
)

_DOCS_EXACT = {
    "README.md",
    "ANALYSIS.md",
    "DEVELOPMENT.md",
    "MODULES_FEATURES.md",
    "LICENSE",
    "BILLING_CHECKLIST.md",
    "BILLING_TRACKER_TEMPLATE.md",
    "GCP_Guide.md",
    "WISE_GUIDE.md",
}

# Always PLATFORM (or reject if PRODUCT requested).
_PLATFORM_PREFIXES = (
    "apps/indexer/",
    "apps/backend/migrations/",
    "deploy/",
    ".github/",
    "scripts/",
    "cloudbuild",
)

_PLATFORM_EXACT = {
    "apps/backend/requirements.txt",
    "apps/backend/requirements-dev.txt",
    "apps/backend/pyproject.toml",
    "apps/backend/alembic.ini",
    "apps/indexer/requirements.txt",
    "apps/indexer/pyproject.toml",
    "docker-compose.yml",
    "Dockerfile",
    "Makefile",
    "env.hybrid.example",
}

_PLATFORM_SUFFIXES = (
    "/requirements.txt",
    "/requirements-dev.txt",
    "/pyproject.toml",
    "/poetry.lock",
    "/Pipfile",
    "/Pipfile.lock",
)

# Product accuracy remediation paths (attestation helper).
TREASURY_PRODUCT_PATHS = {
    "apps/backend/src/treasury_semantics.py",
    "apps/backend/src/schemas/treasury.py",
    "apps/backend/src/services/activity.py",
    "apps/backend/src/services/alert_service.py",
    "apps/backend/src/services/export_csv.py",
    "apps/backend/tests/test_treasury_semantics.py",
    "apps/backend/tests/test_p03_correctness.py",
    "apps/frontend/app/treasury/page.tsx",
    "apps/frontend/components/empty-treasury.tsx",
    "apps/frontend/components/overview-banner.tsx",
    "apps/frontend/app/page.tsx",
    "apps/frontend/app/components/page.tsx",
    "apps/frontend/app/exports/page.tsx",
    "apps/frontend/app/alerts/page.tsx",
    "apps/frontend/lib/api.ts",
    "apps/dashboard/app/treasury/page.tsx",
    "apps/dashboard/lib/api.ts",
    "apps/landing/components/faq.tsx",
    "apps/landing/components/features.tsx",
    "apps/landing/components/use-cases.tsx",
    "apps/console/app/alerts/page.tsx",
    "docs/analysis/PRODUCT-ACCURACY-LAUNCH-BLOCKER-REMEDIATION.md",
}


@dataclass
class Classification:
    mode: str
    ok_for_requested: bool
    buckets: dict[str, list[str]] = field(default_factory=dict)
    reasons: list[str] = field(default_factory=list)
    services: list[str] = field(default_factory=list)
    landing_requires_vercel: bool = False
    audit: dict = field(default_factory=dict)

    def to_json(self) -> str:
        return json.dumps(asdict(self), indent=2, sort_keys=True)


def normalize_path(path: str) -> str:
    """Normalize repo-relative paths without stripping leading dots from '.github'."""
    p = path.strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p


def classify_path(path: str) -> Bucket:
    p = normalize_path(path)
    if not p or p.endswith("/"):
        return Bucket.UNKNOWN

    # Platform exact / suffix wins first (shared deps, migrations tooling).
    if p in _PLATFORM_EXACT:
        return Bucket.PLATFORM
    if any(p.endswith(suf) for suf in _PLATFORM_SUFFIXES):
        return Bucket.PLATFORM
    if any(p.startswith(pref) for pref in _PLATFORM_PREFIXES):
        return Bucket.PLATFORM
    # Backend migration modules sometimes referenced without directory prefix noise
    if "/migrations/versions/" in p or p.startswith("apps/backend/migrations"):
        return Bucket.PLATFORM

    if p in _DOCS_EXACT or any(p.startswith(pref) for pref in _DOCS_PREFIXES):
        return Bucket.DOCS

    if p in _PRODUCT_EXACT or any(p.startswith(pref) for pref in _PRODUCT_PREFIXES):
        # Guard: never treat backend migrations as product even under src-like names
        if "migrations" in Path(p).parts:
            return Bucket.PLATFORM
        return Bucket.PRODUCT

    return Bucket.UNKNOWN


def infer_services(product_files: Iterable[str]) -> list[str]:
    services: set[str] = set()
    for raw in product_files:
        p = normalize_path(raw)
        if p.startswith("apps/backend/"):
            services.add("polkaudit-backend")
        if p.startswith("apps/frontend/") or p.startswith("apps/dashboard/"):
            services.add("polkaudit-frontend")
        if p.startswith("apps/console/"):
            services.add("polkaudit-console")
        if p.startswith("apps/landing/"):
            services.add("vercel-landing")
    return sorted(services)


def classify_files(
    files: Iterable[str],
    *,
    requested_mode: str | None = None,
    base_sha: str | None = None,
    head_sha: str | None = None,
) -> Classification:
    buckets: dict[str, list[str]] = {
        Bucket.PRODUCT.value: [],
        Bucket.PLATFORM.value: [],
        Bucket.DOCS.value: [],
        Bucket.UNKNOWN.value: [],
    }
    for f in files:
        p = normalize_path(f)
        if not p:
            continue
        buckets[classify_path(p).value].append(p)

    for k in buckets:
        buckets[k] = sorted(set(buckets[k]))

    has_product = bool(buckets[Bucket.PRODUCT.value])
    has_platform = bool(buckets[Bucket.PLATFORM.value])
    has_unknown = bool(buckets[Bucket.UNKNOWN.value])
    has_docs = bool(buckets[Bucket.DOCS.value])

    reasons: list[str] = []
    if has_unknown:
        reasons.append("unknown_paths_present")
    if has_platform:
        reasons.append("platform_paths_present")
    if not (has_product or has_platform or has_docs):
        reasons.append("empty_changeset")

    # Auto mode selection when not requested: PRODUCT only if product and/or docs,
    # no platform, no unknown. Docs-only → product mode with empty services.
    if has_unknown:
        auto_mode = "reject"
    elif has_platform:
        auto_mode = "platform"
    elif has_product or has_docs:
        auto_mode = "product"
    else:
        auto_mode = "reject"

    requested = (requested_mode or "").strip().lower() or None
    if requested in ("", "auto", None):
        mode = auto_mode
        ok = mode in ("product", "platform")
        if mode == "reject":
            reasons.append("auto_classification_rejected")
    elif requested == "product":
        # Fail closed — never switch to platform.
        if has_unknown or has_platform:
            mode = "reject"
            ok = False
            reasons.append("product_request_rejected_fail_closed")
        elif has_product or has_docs:
            mode = "product"
            ok = True
        else:
            mode = "reject"
            ok = False
            reasons.append("product_request_empty")
    elif requested == "platform":
        if has_unknown:
            mode = "reject"
            ok = False
            reasons.append("platform_request_has_unknown")
        else:
            mode = "platform"
            ok = True
            if not has_platform and not has_product and not has_docs:
                reasons.append("platform_request_empty_changeset")
                mode = "reject"
                ok = False
    else:
        mode = "reject"
        ok = False
        reasons.append(f"invalid_requested_mode:{requested}")

    services = infer_services(buckets[Bucket.PRODUCT.value]) if mode == "product" else []
    if mode == "platform":
        services = [
            "polkaudit-backend",
            "polkaudit-indexer",
            "polkaudit-frontend",
            "polkaudit-console",
        ]

    landing = any(p.startswith("apps/landing/") for p in buckets[Bucket.PRODUCT.value])

    return Classification(
        mode=mode,
        ok_for_requested=ok,
        buckets=buckets,
        reasons=sorted(set(reasons)),
        services=services,
        landing_requires_vercel=landing,
        audit={
            "base_sha": base_sha,
            "head_sha": head_sha,
            "requested_mode": requested or "auto",
            "auto_mode": auto_mode,
            "file_count": sum(len(v) for v in buckets.values()),
            "treasury_remediation_subset": sorted(
                set(buckets[Bucket.PRODUCT.value] + buckets[Bucket.DOCS.value])
                & TREASURY_PRODUCT_PATHS
            ),
            "treasury_remediation_eligible": (
                mode == "product"
                and ok
                and not has_platform
                and not has_unknown
                and (
                    set(buckets[Bucket.PRODUCT.value] + buckets[Bucket.DOCS.value])
                    <= (TREASURY_PRODUCT_PATHS | set(buckets[Bucket.DOCS.value]))
                    or all(
                        classify_path(p) in (Bucket.PRODUCT, Bucket.DOCS)
                        for p in buckets[Bucket.PRODUCT.value] + buckets[Bucket.DOCS.value]
                    )
                )
            ),
        },
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--files-from",
        help="File containing one changed path per line (git diff --name-only)",
    )
    parser.add_argument("--file", action="append", default=[], help="Changed path")
    parser.add_argument(
        "--requested-mode",
        choices=["auto", "product", "platform"],
        default="auto",
    )
    parser.add_argument("--base-sha")
    parser.add_argument("--head-sha")
    parser.add_argument("--json-out")
    parser.add_argument(
        "--require-mode",
        choices=["product", "platform"],
        help="Exit 2 if classification mode does not equal this value",
    )
    args = parser.parse_args(argv)

    files: list[str] = list(args.file)
    if args.files_from:
        text = Path(args.files_from).read_text(encoding="utf-8")
        files.extend(line.strip() for line in text.splitlines() if line.strip())

    result = classify_files(
        files,
        requested_mode=args.requested_mode,
        base_sha=args.base_sha,
        head_sha=args.head_sha,
    )
    payload = result.to_json()
    if args.json_out:
        Path(args.json_out).write_text(payload + "\n", encoding="utf-8")
    print(payload)

    if not result.ok_for_requested or result.mode == "reject":
        return 1
    if args.require_mode and result.mode != args.require_mode:
        print(
            f"ERROR: required mode {args.require_mode!r} but classified {result.mode!r}",
            file=sys.stderr,
        )
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
