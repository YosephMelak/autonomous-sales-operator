"""Scoped live file memory across prospect_person, system_work, and business scopes."""

from __future__ import annotations

import json
import shutil
import uuid
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from operator_desk.registries.models import MemoryScope


class MemoryEntry(BaseModel):
    entry_id: str
    scope: MemoryScope
    subject_id: str
    key: str
    value: Any
    source: str
    created_at: str
    replaced_by: str | None = None
    forgotten: bool = False
    forgotten_reason: str | None = None
    forgotten_at: str | None = None
    pinned_commitment: bool = False


class ScopedMemoryStore:
    """File-backed live memory store organized into one directory per scope."""

    SCOPES: tuple[MemoryScope, ...] = ("prospect_person", "system_work", "business")

    def __init__(self, base_dir: Path) -> None:
        self.base_dir = base_dir
        for scope in self.SCOPES:
            (self.base_dir / scope).mkdir(parents=True, exist_ok=True)

    def _subject_path(self, scope: MemoryScope, subject_id: str) -> Path:
        safe = "".join(c if c.isalnum() or c in {"-", "_", "."} else "_" for c in subject_id)
        return self.base_dir / scope / f"{safe}.json"

    def _read_file(self, path: Path) -> list[MemoryEntry]:
        if not path.exists():
            return []
        raw = json.loads(path.read_text(encoding="utf-8"))
        return [MemoryEntry.model_validate(item) for item in raw]

    def _write_file(self, path: Path, entries: list[MemoryEntry]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = [e.model_dump(mode="json") for e in entries]
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(path)

    def append_entry(
        self,
        *,
        scope: MemoryScope,
        subject_id: str,
        key: str,
        value: Any,
        source: str,
        created_at: str,
        pinned_commitment: bool = False,
        replace_existing_key: bool = False,
    ) -> MemoryEntry:
        """Append a memory entry, optionally superseding earlier entries for the same key."""
        path = self._subject_path(scope, subject_id)
        entries = self._read_file(path)
        new_id = f"mem-{uuid.uuid4().hex[:12]}"
        if replace_existing_key:
            for existing in entries:
                if existing.key == key and existing.replaced_by is None and not existing.forgotten:
                    existing.replaced_by = new_id
        entry = MemoryEntry(
            entry_id=new_id,
            scope=scope,
            subject_id=subject_id,
            key=key,
            value=value,
            source=source,
            created_at=created_at,
            pinned_commitment=pinned_commitment,
        )
        entries.append(entry)
        self._write_file(path, entries)
        return entry

    def replace_entry(
        self,
        *,
        scope: MemoryScope,
        subject_id: str,
        entry_id: str,
        new_value: Any,
        source: str,
        created_at: str,
        pinned_commitment: bool | None = None,
    ) -> MemoryEntry:
        """Replace a specific entry by ID and record its replacement pointer."""
        path = self._subject_path(scope, subject_id)
        entries = self._read_file(path)
        target = next((e for e in entries if e.entry_id == entry_id), None)
        if target is None:
            raise KeyError(f"Memory entry {entry_id} not found in {scope}/{subject_id}")
        if target.forgotten:
            raise ValueError(f"Cannot replace forgotten memory entry {entry_id}")
        new_id = f"mem-{uuid.uuid4().hex[:12]}"
        target.replaced_by = new_id
        replacement = MemoryEntry(
            entry_id=new_id,
            scope=scope,
            subject_id=subject_id,
            key=target.key,
            value=new_value,
            source=source,
            created_at=created_at,
            pinned_commitment=target.pinned_commitment if pinned_commitment is None else pinned_commitment,
        )
        entries.append(replacement)
        self._write_file(path, entries)
        return replacement

    def forget_entry(
        self,
        *,
        scope: MemoryScope,
        subject_id: str,
        entry_id: str,
        reason: str,
        forgotten_at: str,
    ) -> MemoryEntry:
        """Forget an entry on request: redact its value and keep an audit tombstone."""
        path = self._subject_path(scope, subject_id)
        entries = self._read_file(path)
        target = next((e for e in entries if e.entry_id == entry_id), None)
        if target is None:
            raise KeyError(f"Memory entry {entry_id} not found in {scope}/{subject_id}")
        target.value = "[FORGOTTEN_ON_REQUEST]"
        target.forgotten = True
        target.forgotten_reason = reason
        target.forgotten_at = forgotten_at
        target.pinned_commitment = False
        self._write_file(path, entries)
        return target

    def forget_by_key(
        self,
        *,
        scope: MemoryScope,
        subject_id: str,
        key: str,
        reason: str,
        forgotten_at: str,
    ) -> list[MemoryEntry]:
        """Forget all entries matching a key for a subject."""
        path = self._subject_path(scope, subject_id)
        entries = self._read_file(path)
        updated: list[MemoryEntry] = []
        for entry in entries:
            if entry.key == key and not entry.forgotten:
                entry.value = "[FORGOTTEN_ON_REQUEST]"
                entry.forgotten = True
                entry.forgotten_reason = reason
                entry.forgotten_at = forgotten_at
                entry.pinned_commitment = False
                updated.append(entry)
        if updated:
            self._write_file(path, entries)
        return updated

    def get_all_entries(self, scope: MemoryScope, subject_id: str) -> list[MemoryEntry]:
        return self._read_file(self._subject_path(scope, subject_id))

    def get_active_entries(self, scope: MemoryScope, subject_id: str) -> list[MemoryEntry]:
        return [
            e
            for e in self.get_all_entries(scope, subject_id)
            if e.replaced_by is None and not e.forgotten
        ]

    def get_latest_value(self, scope: MemoryScope, subject_id: str, key: str, default: Any = None) -> Any:
        active = [e for e in self.get_active_entries(scope, subject_id) if e.key == key]
        if not active:
            return default
        return active[-1].value

    def get_commitments(self, scope: MemoryScope, subject_id: str) -> list[MemoryEntry]:
        return [
            e
            for e in self.get_active_entries(scope, subject_id)
            if e.pinned_commitment
        ]

    def list_subjects(self, scope: MemoryScope) -> list[str]:
        scope_dir = self.base_dir / scope
        return sorted(p.stem for p in scope_dir.glob("*.json"))

    def snapshot_to(self, dest_dir: Path) -> dict[str, int]:
        """Copy all live scoped memory files to a weekly snapshot directory."""
        if dest_dir.exists():
            shutil.rmtree(dest_dir)
        dest_dir.mkdir(parents=True, exist_ok=True)
        counts: dict[str, int] = {}
        for scope in self.SCOPES:
            src_scope = self.base_dir / scope
            dst_scope = dest_dir / scope
            dst_scope.mkdir(parents=True, exist_ok=True)
            files = list(src_scope.glob("*.json"))
            for f in files:
                shutil.copy2(f, dst_scope / f.name)
            counts[scope] = len(files)
        return counts
