"""JSON file-backed file storage provider."""

from __future__ import annotations

import base64
import json
import os
import re
import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, AsyncIterator

from qodalis_server_filesystem import (
    FileEntry,
    FileStat,
    FileStorageConflictError,
    FileStorageExistsError,
    FileStorageIsADirectoryError,
    FileStorageNotADirectoryError,
    FileStorageNotFoundError,
    FileStoragePermissionError,
    IFileStorageProvider,
    WriteCondition,
)


@dataclass
class JsonFileProviderOptions:
    """Configuration for the JSON file storage provider."""

    file_path: str


@dataclass
class _FileNode:
    """Internal tree node representing a file or directory."""

    name: str
    type: str  # 'file' or 'directory'
    content: str = ""  # base64 or plain text stored as string
    children: list[_FileNode] = field(default_factory=list)
    created_at: str = ""
    modified_at: str = ""
    size: int = 0
    permissions: str | None = None
    #: ``"base64"`` when ``content`` holds bytes that are not UTF-8 (text is stored as text).
    encoding: str | None = None
    #: Files: the change counter this file got when its content last changed (unique in the storage, so it is the etag).
    rev: int | None = None

    def __post_init__(self) -> None:
        if not self.created_at:
            now = datetime.now(timezone.utc).isoformat()
            self.created_at = now
            self.modified_at = now
        if self.type == "directory":
            self.permissions = "drwxr-xr-x"
        else:
            self.permissions = "-rw-r--r--"

    def to_dict(self) -> dict[str, Any]:
        """Serialize node to a JSON-compatible dict."""
        out: dict[str, Any] = {
            "name": self.name,
            "type": self.type,
            "content": self.content,
            "children": [child.to_dict() for child in self.children],
            "created_at": self.created_at,
            "modified_at": self.modified_at,
            "size": self.size,
            "permissions": self.permissions,
        }
        if self.encoding:
            out["encoding"] = self.encoding
        if self.rev is not None:
            out["rev"] = self.rev
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> _FileNode:
        """Deserialize a node from a dict."""
        node = cls(
            name=data["name"],
            type=data["type"],
            content=data.get("content", ""),
            created_at=data.get("created_at", ""),
            modified_at=data.get("modified_at", ""),
            size=data.get("size", 0),
            permissions=data.get("permissions"),
            encoding=data.get("encoding"),
            rev=data.get("rev") if isinstance(data.get("rev"), int) else None,
        )
        node.children = [
            cls.from_dict(child) for child in data.get("children", [])
        ]
        return node

    def get_child(self, name: str) -> _FileNode | None:
        """Find a child by name."""
        for child in self.children:
            if child.name == name:
                return child
        return None

    def add_child(self, child: _FileNode) -> None:
        """Add a child node."""
        self.children.append(child)

    def remove_child(self, name: str) -> None:
        """Remove a child by name."""
        self.children = [c for c in self.children if c.name != name]


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _encode_content(data: bytes) -> tuple[str, str | None]:
    """The content and encoding to store for these bytes: text as text, anything else as base64."""
    try:
        return data.decode("utf-8"), None
    except UnicodeDecodeError:
        return base64.b64encode(data).decode("ascii"), "base64"


def _bytes_of(node: _FileNode) -> bytes:
    """The bytes of a file node."""
    if node.encoding == "base64":
        return base64.b64decode(node.content)
    return node.content.encode("utf-8")


def _etag_of(node: _FileNode, generation: str) -> str:
    """The etag of a file node: the generation of the storage (made when it is created, saved with the tree, so a storage made again never repeats an etag)
    and its change counter in hex, raised by every write."""
    return f"{generation}-{format(node.rev or 0, 'x')}"


def _normalize_path(path: str) -> str:
    """Normalize *path* to a canonical form (strip leading/trailing slashes)."""
    path = path.strip("/").strip()
    if path in ("", "."):
        return ""
    parts: list[str] = []
    for segment in path.split("/"):
        if segment in ("", "."):
            continue
        if segment == "..":
            if parts:
                parts.pop()
        else:
            parts.append(segment)
    return "/".join(parts)


class JsonFileStorageProvider(IFileStorageProvider):
    """File storage provider backed by a JSON file on disk.

    Uses the same tree structure as ``InMemoryFileStorageProvider`` but
    persists all data to a JSON file after every write mutation.

    The file is ``{"counter": n, "root": ...}``: one change counter for the whole tree, saved with it, so an etag
    (a file's counter in hex) is never used twice.  A file saved before counters existed (the bare root node) is
    read and its files are numbered when it is loaded.
    """

    def __init__(self, options: JsonFileProviderOptions) -> None:
        self._file_path = options.file_path
        #: The last change counter handed out.
        self._counter = 0
        #: Made when the storage is created and saved with the tree.
        self._generation = ""
        self._root = self._load()
        fresh = not self._generation
        if fresh:
            self._generation = format(time.time_ns() // 1_000_000, "x") + format(secrets.randbelow(0x10000), "04x")
        if self._number_files(self._root) or fresh and os.path.exists(self._file_path):
            self._save()

    def _number_files(self, node: _FileNode) -> bool:
        """Gives every file without a counter one (a tree saved before counters existed); True when it did."""
        changed = False
        if node.type == "file" and node.rev is None:
            self._counter += 1
            node.rev = self._counter
            changed = True
        for child in node.children:
            changed = self._number_files(child) or changed
        return changed

    def _next_rev(self) -> int:
        self._counter += 1
        return self._counter

    def _highest_rev(self, node: _FileNode) -> int:
        return max([node.rev or 0, *(self._highest_rev(c) for c in node.children)])

    def _load(self) -> _FileNode:
        """Read the JSON file and deserialize the tree.

        If the file does not exist, return an empty root node.
        """
        if not os.path.exists(self._file_path):
            return _FileNode(name="", type="directory")
        with open(self._file_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and "root" in data and "type" not in data:
            counter = data.get("counter")
            self._counter = counter if isinstance(counter, int) and not isinstance(counter, bool) else 0
            generation = data.get("generation")
            # only plain hex is taken (a hand-edited value would end up in the ETag header); anything else makes a new generation
            self._generation = generation if isinstance(generation, str) and re.fullmatch(r"[0-9a-f]{4,20}", generation) else ""
            root = _FileNode.from_dict(data["root"])
        else:
            root = _FileNode.from_dict(data)  # the format before counters
        # never below the highest counter on a file (a tree edited by hand)
        self._counter = max(self._counter, self._highest_rev(root))
        return root

    def _save(self) -> None:
        """Serialize the tree to JSON and write it to disk.

        Creates parent directories if they do not exist.
        """
        parent_dir = os.path.dirname(self._file_path)
        if parent_dir:
            os.makedirs(parent_dir, exist_ok=True)
        with open(self._file_path, "w", encoding="utf-8") as f:
            json.dump({"generation": self._generation, "counter": self._counter, "root": self._root.to_dict()}, f, indent=2, ensure_ascii=False)

    @property
    def name(self) -> str:
        return "json-file"

    async def list(self, path: str) -> list[FileEntry]:
        node = self._resolve(_normalize_path(path))
        if node is None:
            raise FileStorageNotFoundError(path)
        if node.type != "directory":
            raise FileStorageNotADirectoryError(path)

        entries: list[FileEntry] = []
        for child in sorted(node.children, key=lambda n: n.name):
            entries.append(
                FileEntry(
                    name=child.name,
                    type=child.type,
                    size=child.size,
                    modified=child.modified_at,
                    permissions=child.permissions,
                    etag=_etag_of(child, self._generation) if child.type == "file" else None,
                )
            )
        return entries

    async def read_file(self, path: str) -> str:
        node = self._resolve(_normalize_path(path))
        if node is None:
            raise FileStorageNotFoundError(path)
        if node.type == "directory":
            raise FileStorageIsADirectoryError(path)
        return _bytes_of(node).decode("utf-8", errors="replace")

    async def write_file(self, path: str, content: str | bytes) -> None:
        self._write_sync(path, content)

    def _write_sync(self, path: str, content: str | bytes) -> None:
        norm = _normalize_path(path)
        if not norm:
            raise FileStorageIsADirectoryError(path)

        parts = norm.split("/")
        parent = self._ensure_parents(parts[:-1], path)
        file_name = parts[-1]

        data = content.encode("utf-8") if isinstance(content, str) else bytes(content)
        stored, encoding = _encode_content(data)
        now = _now_iso()

        existing = parent.get_child(file_name)
        if existing is not None and existing.type == "directory":
            raise FileStorageIsADirectoryError(path)

        if existing is not None:
            existing.content = stored
            existing.encoding = encoding
            existing.size = len(data)
            existing.modified_at = now
            existing.rev = self._next_rev()
        else:
            parent.add_child(
                _FileNode(
                    name=file_name,
                    type="file",
                    content=stored,
                    encoding=encoding,
                    created_at=now,
                    modified_at=now,
                    size=len(data),
                    rev=self._next_rev(),
                )
            )
        self._save()

    async def etag(self, path: str) -> str:
        """The change counter of the file in hex; no content is read."""
        node = self._resolve(_normalize_path(path))
        if node is None:
            raise FileStorageNotFoundError(path)
        if node.type == "directory":
            raise FileStorageIsADirectoryError(path)
        return _etag_of(node, self._generation)

    async def write_file_if(self, path: str, content: bytes, condition: WriteCondition) -> str:
        """Checks the condition and writes in one step (no await between them); returns the new etag."""
        norm = _normalize_path(path)
        node = self._resolve(norm)
        if node is not None and node.type == "directory":
            raise FileStorageIsADirectoryError(path)
        current = _etag_of(node, self._generation) if node is not None else None
        if condition.if_none_match == "*" and current is not None:
            raise FileStorageExistsError(path)
        if condition.if_match is not None and (current is None or current != condition.if_match):
            raise FileStorageConflictError(path, current)
        self._write_sync(path, content)
        written = self._resolve(norm)
        assert written is not None
        return _etag_of(written, self._generation)

    async def read_bytes(self, path: str, max_bytes: int) -> bytes:
        """At most ``max_bytes`` from the start of the file."""
        return _bytes_of(self._file(path))[:max_bytes]

    async def read_range(self, path: str, start: int, end: int) -> AsyncIterator[bytes]:
        """The bytes ``start`` to ``end`` (both inclusive)."""
        data = _bytes_of(self._file(path))
        yield data[start : end + 1]

    def _file(self, path: str) -> _FileNode:
        node = self._resolve(_normalize_path(path))
        if node is None:
            raise FileStorageNotFoundError(path)
        if node.type == "directory":
            raise FileStorageIsADirectoryError(path)
        return node

    async def stat(self, path: str) -> FileStat:
        node = self._resolve(_normalize_path(path))
        if node is None:
            raise FileStorageNotFoundError(path)
        return FileStat(
            name=node.name,
            type=node.type,
            size=node.size,
            created=node.created_at,
            modified=node.modified_at,
            permissions=node.permissions,
            etag=_etag_of(node, self._generation) if node.type == "file" else None,
        )

    async def mkdir(self, path: str, recursive: bool = False) -> None:
        norm = _normalize_path(path)
        if not norm:
            return  # root always exists

        parts = norm.split("/")
        if recursive:
            self._ensure_parents(parts, path)
        else:
            parent = self._ensure_parents(parts[:-1], path, create=False)
            dir_name = parts[-1]
            existing = parent.get_child(dir_name)
            if existing is not None:
                if existing.type != "directory":
                    raise FileStorageExistsError(path)
                return  # already exists
            parent.add_child(_FileNode(name=dir_name, type="directory"))
        self._save()

    async def remove(self, path: str, recursive: bool = False) -> None:
        norm = _normalize_path(path)
        if not norm:
            raise FileStoragePermissionError(path)

        parts = norm.split("/")
        parent = self._resolve("/".join(parts[:-1]))
        if parent is None or parent.get_child(parts[-1]) is None:
            raise FileStorageNotFoundError(path)

        node = parent.get_child(parts[-1])
        if node is not None and node.type == "directory" and node.children and not recursive:
            raise FileStorageNotADirectoryError(path)

        parent.remove_child(parts[-1])
        self._save()

    async def copy(self, src: str, dest: str) -> None:
        src_node = self._resolve(_normalize_path(src))
        if src_node is None:
            raise FileStorageNotFoundError(src)

        dest_norm = _normalize_path(dest)
        if not dest_norm:
            raise FileStorageIsADirectoryError(dest)

        parts = dest_norm.split("/")
        parent = self._ensure_parents(parts[:-1], dest)
        # Remove existing child with same name if any
        parent.remove_child(parts[-1])
        parent.add_child(self._deep_copy(src_node, parts[-1]))
        self._save()

    async def move(self, src: str, dest: str) -> None:
        src_norm = _normalize_path(src)
        if not src_norm:
            raise FileStoragePermissionError(src)

        src_node = self._resolve(src_norm)
        if src_node is None:
            raise FileStorageNotFoundError(src)

        dest_norm = _normalize_path(dest)
        if not dest_norm:
            raise FileStorageIsADirectoryError(dest)

        dest_parts = dest_norm.split("/")
        dest_parent = self._ensure_parents(dest_parts[:-1], dest)

        # Copy node to new location
        dest_parent.remove_child(dest_parts[-1])
        dest_parent.add_child(self._deep_copy(src_node, dest_parts[-1], keep_rev=True))  # a move keeps each file's etag

        # Remove from old location
        src_parts = src_norm.split("/")
        src_parent = self._resolve("/".join(src_parts[:-1]))
        if src_parent is not None:
            src_parent.remove_child(src_parts[-1])
        self._save()

    async def exists(self, path: str) -> bool:
        return self._resolve(_normalize_path(path)) is not None

    async def get_download_stream(self, path: str) -> AsyncIterator[bytes]:
        node = self._resolve(_normalize_path(path))
        if node is None:
            raise FileStorageNotFoundError(path)
        if node.type == "directory":
            raise FileStorageIsADirectoryError(path)

        async def _stream() -> AsyncIterator[bytes]:
            yield _bytes_of(node)

        return _stream()

    async def upload_file(self, path: str, content: bytes) -> None:
        await self.write_file(path, content)

    def _resolve(self, norm_path: str) -> _FileNode | None:
        """Walk the tree and return the node at *norm_path*, or ``None``."""
        if not norm_path:
            return self._root
        node = self._root
        for part in norm_path.split("/"):
            child = node.get_child(part)
            if child is None or node.type != "directory":
                return None
            node = child
        return node

    def _ensure_parents(
        self, parts: list[str], original_path: str, *, create: bool = True
    ) -> _FileNode:
        """Ensure all parent directories exist for *parts*.

        Returns the final parent node. If *create* is ``False``, raises
        ``FileStorageNotFoundError`` when a segment is missing.
        """
        node = self._root
        for part in parts:
            child = node.get_child(part)
            if child is None:
                if not create:
                    raise FileStorageNotFoundError(original_path)
                new_dir = _FileNode(name=part, type="directory")
                node.add_child(new_dir)
                child = new_dir
            if child.type != "directory":
                raise FileStorageNotADirectoryError(original_path)
            node = child
        return node

    def _deep_copy(self, node: _FileNode, new_name: str, keep_rev: bool = False) -> _FileNode:
        """Recursively copy a node tree, assigning *new_name* to the root copy."""
        now = _now_iso()
        copy = _FileNode(
            name=new_name,
            type=node.type,
            content=node.content,
            encoding=node.encoding,
            created_at=now,
            modified_at=now,
            size=node.size,
            permissions=node.permissions,
            rev=(node.rev if keep_rev else self._next_rev()) if node.type == "file" else None,
        )
        for child in node.children:
            copy.add_child(self._deep_copy(child, child.name, keep_rev))
        return copy
