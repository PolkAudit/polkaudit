"""Block-accurate Substrate runtime metadata cache & direct SCALE decoder.

Decouples historical SCALE decoding from SubstrateInterface's mutable,
non-thread-safe WebSocket state and avoids per-block chain_getHeader /
state_getRuntimeVersion RPC round trips.

Substrate runtime semantics:
- Block N's extrinsics and System.Events execute under the runtime active at
  `parentHash` (block N - 1), or `block_hash` itself for genesis.
- When a runtime upgrade occurs in block U, block U executes under parent(U)'s
  runtime and records `DigestItem::RuntimeEnvironmentUpdated` (`0x08`) in its
  header digest logs and `System.CodeUpdated` in its events. Block U + 1 is the
  first block whose `parentHash == hash(U)` and therefore executes under the
  new runtime.
- Cache key is the full 4-tuple `(spec_name, spec_version, impl_version,
  transaction_version)` rather than `specVersion` alone, paired with the
  SHA-256 of the raw metadata hex bytes for auditability.
"""

from __future__ import annotations

from collections import OrderedDict
import gc
import hashlib
from dataclasses import dataclass
from typing import Awaitable, Callable

import structlog
from scalecodec.base import RuntimeConfigurationObject, ScaleBytes
from scalecodec.type_registry import load_type_registry_preset

logger = structlog.get_logger()

# Constant Substrate storage key: twox128("System") + twox128("Events")
SYSTEM_EVENTS_STORAGE_KEY = (
    "0x26aa394eea5630e07c48ae0c9558cef780d41e5e16056765bc8461851072c9d7"
)

# SCALE-encoded DigestItem::RuntimeEnvironmentUpdated variant byte
RUNTIME_ENV_UPDATED_DIGEST = "0x08"

GENESIS_PARENT_HASH = "0x" + "0" * 64


def normalize_http_rpc_url(url: str) -> str:
    """Convert ws(s):// Substrate RPC URLs to http(s):// for JSON-RPC POST."""
    if url.startswith("wss://"):
        return "https://" + url[len("wss://") :]
    if url.startswith("ws://"):
        return "http://" + url[len("ws://") :]
    return url


def runtime_block_hash_for(block_hash: str, parent_hash: str | None) -> str:
    """Return the block hash whose runtime state governs `block_hash`."""
    if not parent_hash or parent_hash == GENESIS_PARENT_HASH or parent_hash == "0x":
        return block_hash
    return parent_hash


def has_runtime_upgrade_digest(header: dict | None) -> bool:
    """Return True if header digest logs contain RuntimeEnvironmentUpdated (0x08)."""
    if not isinstance(header, dict):
        return False
    digest = header.get("digest") or {}
    logs = digest.get("logs") or []
    return any(isinstance(entry, str) and entry.lower() == RUNTIME_ENV_UPDATED_DIGEST for entry in logs)


def has_code_updated_event(events: list | None) -> bool:
    """Return True if decoded System.Events contains System.CodeUpdated."""
    for ev in events or []:
        inner = ev.get("event") if isinstance(ev, dict) else None
        if inner is None and isinstance(ev, dict):
            inner = ev
        if not isinstance(inner, dict):
            continue
        module = inner.get("module_id") or inner.get("event_module") or inner.get("pallet")
        event_id = inner.get("event_id") or inner.get("event_method") or inner.get("method")
        if module == "System" and event_id == "CodeUpdated":
            return True
    return False


@dataclass(frozen=True)
class RuntimeKey:
    spec_name: str
    spec_version: int
    impl_version: int
    transaction_version: int

    @classmethod
    def from_rpc(cls, rv: dict) -> "RuntimeKey":
        return cls(
            spec_name=str(rv["specName"]),
            spec_version=int(rv["specVersion"]),
            impl_version=int(rv.get("implVersion", 0)),
            transaction_version=int(rv.get("transactionVersion", 0)),
        )


@dataclass(frozen=True)
class RuntimeBundle:
    """Immutable decoded runtime metadata + type registry for a RuntimeKey."""

    key: RuntimeKey
    metadata_sha256: str
    runtime_config: RuntimeConfigurationObject
    metadata: object  # MetadataVersioned
    events_type_string: str
    ss58_format: int

    @classmethod
    def build(
        cls,
        key: RuntimeKey,
        metadata_hex: str,
        type_registry_preset: str = "polkadot",
    ) -> "RuntimeBundle":
        if not metadata_hex or not isinstance(metadata_hex, str):
            raise RuntimeError(f"Empty metadata hex for runtime {key}")

        meta_sha = hashlib.sha256(metadata_hex.encode("ascii")).hexdigest()
        rc = RuntimeConfigurationObject(ss58_format=0)
        rc.update_type_registry(load_type_registry_preset("core"))
        if type_registry_preset:
            rc.update_type_registry(load_type_registry_preset(type_registry_preset))

        meta_obj = rc.create_scale_object("MetadataVersioned", data=ScaleBytes(metadata_hex))
        meta_obj.decode()

        if getattr(meta_obj, "portable_registry", None) is not None:
            rc.add_portable_registry(meta_obj)
        rc.set_active_spec_version_id(key.spec_version)

        ss58_format = 0
        system_pallet = meta_obj.get_metadata_pallet("System")
        if system_pallet is not None:
            for const in getattr(system_pallet, "constants", []) or []:
                if getattr(const, "name", None) == "SS58Prefix":
                    ss58_obj = rc.create_scale_object(
                        const.type, data=ScaleBytes(const.constant_value)
                    )
                    ss58_obj.decode()
                    ss58_format = int(ss58_obj.value)
                    rc.ss58_format = ss58_format
                    break

        try:
            rc.create_scale_object("sp_weights::weight_v2::Weight")
            rc.update_type_registry_types({"Weight": "sp_weights::weight_v2::Weight"})
        except NotImplementedError:
            rc.update_type_registry_types({"Weight": "WeightV1"})

        if system_pallet is None:
            raise RuntimeError(f"System pallet missing in metadata for {key}")
        ev_sf = system_pallet.get_storage_function("Events")
        if ev_sf is None:
            raise RuntimeError(f"System.Events storage function missing in metadata for {key}")
        events_type_string = ev_sf.get_value_type_string()

        return cls(
            key=key,
            metadata_sha256=meta_sha,
            runtime_config=rc,
            metadata=meta_obj,
            events_type_string=events_type_string,
            ss58_format=ss58_format,
        )

    def decode_extrinsic(self, ext_hex: str):
        obj = self.runtime_config.create_scale_object(
            type_string="Extrinsic",
            data=ScaleBytes(ext_hex),
            metadata=self.metadata,
        )
        obj.decode()
        return obj

    def decode_events(self, raw_events_hex: str) -> list[dict]:
        ev_obj = self.runtime_config.create_scale_object(
            type_string=self.events_type_string,
            data=ScaleBytes(raw_events_hex),
            metadata=self.metadata,
        )
        ev_obj.decode()
        out: list[dict] = []
        for elem in getattr(ev_obj, "elements", []) or []:
            if hasattr(elem, "value"):
                out.append(elem.value if isinstance(elem.value, dict) else {"event": elem.value})
            elif isinstance(elem, dict):
                out.append(elem)
        return out


RpcCall = Callable[[str, list], Awaitable[object]]


class RuntimeMetadataCache:
    """Caches RuntimeBundle by RuntimeKey and tracks sequential upgrade boundaries."""

    def __init__(
        self,
        *,
        type_registry_preset: str = "polkadot",
        verify_interval: int = 500,
        max_cached_runtimes: int = 1,
    ) -> None:
        self.type_registry_preset = type_registry_preset
        self.verify_interval = max(1, int(verify_interval))
        self.max_cached_runtimes = max(1, int(max_cached_runtimes))
        self._bundles: OrderedDict[RuntimeKey, RuntimeBundle] = OrderedDict()
        self._active_key: RuntimeKey | None = None
        self._last_committed_hash: str | None = None
        self._runtime_dirty: bool = True
        self._blocks_since_verify: int = 0
        self.cache_hits: int = 0
        self.cache_misses: int = 0
        self.runtime_version_rpcs: int = 0
        self.metadata_rpcs: int = 0

    @property
    def cached_keys(self) -> list[RuntimeKey]:
        return list(self._bundles.keys())

    async def resolve_for_block(
        self,
        rpc_call: RpcCall,
        *,
        block_hash: str,
        parent_hash: str | None,
        force_verify: bool = False,
    ) -> tuple[RuntimeBundle, bool]:
        """Return `(RuntimeBundle, verified_via_rpc)` for `block_hash`.

        Skips `state_getRuntimeVersion` only when advancing contiguously from
        `_last_committed_hash`, no runtime upgrade was signalled on the prior
        block, and `verify_interval` has not elapsed.
        """
        can_reuse = (
            not force_verify
            and self._active_key is not None
            and not self._runtime_dirty
            and self._last_committed_hash is not None
            and parent_hash == self._last_committed_hash
            and self._blocks_since_verify < self.verify_interval
        )
        if can_reuse and self._active_key in self._bundles:
            self.cache_hits += 1
            self._bundles.move_to_end(self._active_key)
            return self._bundles[self._active_key], False

        rv_hash = runtime_block_hash_for(block_hash, parent_hash)
        rv = await rpc_call("state_getRuntimeVersion", [rv_hash])
        self.runtime_version_rpcs += 1
        if not isinstance(rv, dict) or "specVersion" not in rv or "specName" not in rv:
            raise RuntimeError(f"Invalid state_getRuntimeVersion response for {rv_hash}: {rv!r}")

        key = RuntimeKey.from_rpc(rv)
        bundle = self._bundles.get(key)
        if bundle is None:
            meta_hex = await rpc_call("state_getMetadata", [rv_hash])
            self.metadata_rpcs += 1
            if not isinstance(meta_hex, str) or not meta_hex.startswith("0x"):
                raise RuntimeError(f"Invalid state_getMetadata response for {rv_hash}")
            # Evict BEFORE decoding the new metadata so two ~80 MiB SCALE
            # registries never coexist unnecessarily on RAM-constrained hosts.
            evicted = False
            while len(self._bundles) >= self.max_cached_runtimes:
                evicted_key, _ = self._bundles.popitem(last=False)
                evicted = True
                logger.info(
                    "Evicted oldest runtime metadata bundle to bound RAM",
                    evicted_runtime=str(evicted_key),
                    max_cached_runtimes=self.max_cached_runtimes,
                )
            if evicted:
                gc.collect()
            bundle = RuntimeBundle.build(
                key, meta_hex, type_registry_preset=self.type_registry_preset
            )
            self._bundles[key] = bundle
            self._bundles.move_to_end(key)
            self.cache_misses += 1
            logger.info(
                "Loaded runtime metadata bundle",
                spec_name=key.spec_name,
                spec_version=key.spec_version,
                impl_version=key.impl_version,
                transaction_version=key.transaction_version,
                metadata_sha256=bundle.metadata_sha256[:16],
                events_type=bundle.events_type_string,
            )
        else:
            self._bundles.move_to_end(key)
            self.cache_hits += 1

        self._active_key = key
        self._runtime_dirty = False
        self._blocks_since_verify = 0
        return bundle, True

    def record_block_processed(
        self,
        *,
        block_hash: str,
        header: dict | None,
        events: list | None,
        runtime_key: RuntimeKey,
    ) -> None:
        """Advance sequential tracking and flag next block if an upgrade occurred."""
        self._active_key = runtime_key
        self._last_committed_hash = block_hash
        self._blocks_since_verify += 1
        if has_runtime_upgrade_digest(header) or has_code_updated_event(events):
            self._runtime_dirty = True
            logger.info(
                "Detected runtime upgrade marker; next block will refresh runtime version",
                block_hash=block_hash,
                digest_0x08=has_runtime_upgrade_digest(header),
                code_updated_event=has_code_updated_event(events),
            )

    def invalidate(self) -> None:
        """Force runtime re-verification on the next block (e.g., after retry/error)."""
        self._runtime_dirty = True
