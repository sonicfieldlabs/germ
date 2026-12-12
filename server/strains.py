from __future__ import annotations

import json
from threading import RLock
from uuid import uuid4

from server.schemas import StrainCard
from server.storage import StorageManager, safe_stem, utc_now_iso

MAX_STRAINS = 512
MAX_STRAIN_REGISTRY_BYTES = 10_000_000


class StrainRegistryError(RuntimeError):
    """An invalid or unreadable registry must stay intact until explicit recovery."""


class StrainRegistry:
    def __init__(self, storage: StorageManager) -> None:
        self.storage = storage
        self.strain_dir = storage.settings.output_root / "strains"
        self.registry_path = self.strain_dir / "strains.json"
        self.backup_path = self.strain_dir / "strains.previous.json"
        self._lock = RLock()
        self.strain_dir.mkdir(parents=True, exist_ok=True)

    def list_strains(self) -> list[StrainCard]:
        with self._lock:
            return self._load()

    def get_strain(self, strain_id: str) -> StrainCard:
        with self._lock:
            for strain in self._load():
                if strain.id == strain_id:
                    return strain
        raise KeyError(strain_id)

    def save_strain(self, strain: StrainCard) -> StrainCard:
        now = utc_now_iso()
        with self._lock:
            strains = self._load()
            existing = next((item for item in strains if item.id and item.id == strain.id), None)
            if existing is None and len(strains) >= MAX_STRAINS:
                raise ValueError(f"strain registry limit reached ({MAX_STRAINS})")
            strain_id = strain.id or self._next_id(strain)
            if not strain_id.strip():
                raise ValueError("Strain ID cannot be blank")
            created_at = strain.created_at or (existing.created_at if existing else None) or now
            saved = strain.model_copy(
                update={
                    "id": strain_id,
                    "created_at": created_at,
                    "updated_at": now,
                }
            )
            next_strains = [item for item in strains if item.id != strain_id]
            next_strains.append(saved)
            next_strains.sort(key=lambda item: (item.name.lower(), item.id or ""))
            self._write(next_strains)
        return saved

    def delete_strain(self, strain_id: str) -> None:
        with self._lock:
            strains = self._load()
            next_strains = [strain for strain in strains if strain.id != strain_id]
            if len(next_strains) == len(strains):
                raise KeyError(strain_id)
            self._write(next_strains)

    def resolve_paths(
        self, strain_ids: list[str], direct_paths: list[str] | None = None
    ) -> list[str]:
        paths: list[str] = []
        direct_paths = direct_paths or []
        with self._lock:
            strains = self._load()
        by_id = {strain.id: strain for strain in strains if strain.id}
        for strain_id in strain_ids:
            strain = by_id.get(strain_id)
            if not strain:
                raise KeyError(strain_id)
            if not strain.path:
                raise ValueError(f"strain has no adapter path: {strain_id}")
            paths.append(strain.path)
        paths.extend(path for path in direct_paths if path)
        return list(dict.fromkeys(paths))

    def _next_id(self, strain: StrainCard) -> str:
        base = safe_stem(strain.name or strain.path, fallback="strain").lower()
        return f"strain_{base}_{uuid4().hex[:8]}"

    def _read(self, path) -> list[StrainCard]:
        try:
            if self.strain_dir.is_symlink() or path.is_symlink() or not path.is_file():
                raise ValueError
            with path.open("rb") as stream:
                payload = stream.read(MAX_STRAIN_REGISTRY_BYTES + 1)
            if len(payload) > MAX_STRAIN_REGISTRY_BYTES:
                raise ValueError
            data = json.loads(payload)
            rows = data.get("strains") if isinstance(data, dict) else data
            if not isinstance(rows, list) or len(rows) > MAX_STRAINS:
                raise ValueError
            cards = [StrainCard.model_validate(item) for item in rows]
            ids = {card.id for card in cards if card.id and card.id.strip()}
            if len(ids) != len(cards):
                raise ValueError
            return cards
        except (ValueError, OSError, RecursionError) as exc:
            raise StrainRegistryError(
                f"Cannot validate {path.name}. Writes are paused. Preserve the file and check the Strains backup."
            ) from exc

    def _load(self) -> list[StrainCard]:
        if not self.registry_path.exists() and not self.registry_path.is_symlink():
            if self.backup_path.exists() or self.strain_dir.is_symlink():
                raise StrainRegistryError("Missing Strains registry. Check the last valid backup.")
            return []
        return self._read(self.registry_path)

    def restore_backup(self) -> list[StrainCard]:
        with self._lock:
            try:
                self._load()
            except StrainRegistryError:
                pass
            else:
                raise StrainRegistryError(
                    "The current Strains registry is valid. Recovery refused."
                )
            cards = self._read(self.backup_path)
            try:
                restored = self._document(cards)
            except ValueError as exc:
                raise StrainRegistryError(
                    "The restored registry would exceed the storage limit."
                ) from exc
            if self.registry_path.is_symlink():
                raise StrainRegistryError("Cannot recover over a symlink.")
            if self.registry_path.exists():
                # A hard link preserves the original bytes even if replace fails.
                damaged = self.strain_dir / f"strains.damaged.{uuid4().hex}.json"
                damaged.hardlink_to(self.registry_path)
            self.storage.write_json_atomic(self.registry_path, restored, touch_library=True)
            return cards

    @staticmethod
    def _document(strains):
        data = {
            "type": "strain_registry",
            "updated_at": utc_now_iso(),
            "strains": [strain.model_dump(mode="json") for strain in strains],
        }
        if (
            len(json.dumps(data, indent=2, sort_keys=True, allow_nan=False).encode())
            > MAX_STRAIN_REGISTRY_BYTES
        ):
            raise ValueError("Strains registry exceeds the storage limit")
        return data

    def _write(self, strains: list[StrainCard]) -> None:
        data = self._document(strains)
        if self.registry_path.exists():
            previous = self._document(self._read(self.registry_path))
            self.storage.write_json_atomic(self.backup_path, previous)
        self.storage.write_json_atomic(self.registry_path, data, touch_library=True)
        if not self.backup_path.exists():
            self.storage.write_json_atomic(self.backup_path, data)
