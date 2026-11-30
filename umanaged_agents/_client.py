# Extracted from MVPD sdk/python/mvpd/__init__.py (sha256 9753839637f9002181659b90c17a2acf6fec7451ce4545054912e44156d5f0cf); renamed to MVPP.
"""MVPP Python SDK for the public protocol mvpp-public-v1-draft.1 (docs/技术方案/protocol-v1).

Typed wrapper of the HTTP API; field names are the HTTP snake_case names. No Task API exists:
inputs, custom tool results, interrupts and close are events sent to a Session.
"""
from __future__ import annotations

import mimetypes
import hashlib
import os
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional

from ._core import (
    PROTOCOL,
    APIStatusError,
    BinaryResponse,
    BufferOverflow,
    CursorLoop,
    EventStream,
    FilePage,
    MVPPError,
    Obj,
    Page,
    Transport,
    TransportError,
    multipart,
)
from ._turns import Turn, TurnResult, _key
import ssl as _ssl
import time as _time


_q = lambda v: urllib.parse.quote(v, safe="")  # noqa: E731


def _clean(**kw: Any) -> Dict[str, Any]:
    return {k: v for k, v in kw.items() if v is not None}


class _Res:
    def __init__(self, t: Transport):
        self._t = t


class Models(_Res):
    def list(self, *, include_unavailable: Optional[bool] = None, extra_headers: Optional[Dict[str, str]] = None) -> Obj:
        """Open models (default first). ``include_unavailable=True`` also returns closed ones with ``unavailable_reason``."""
        query = _clean(include_unavailable=None if include_unavailable is None else ("true" if include_unavailable else "false"))
        return Obj(self._t.request("GET", "/models", query=query or None, extra_headers=extra_headers))


class Environments(_Res):
    def list(self, *, limit: Optional[int] = None, page: Optional[str] = None, archived: Optional[str] = None, extra_headers=None) -> Page:
        """`archived` (#716): "false" (default, not archived), "true" (archived only) or "all". Each environment has
        `available` (false: it cannot start a new Session) and `unavailable_reason` ("archived" or "template_retired")."""
        body = self._t.request("GET", "/environments", query=_clean(limit=limit, page=page, archived=archived), extra_headers=extra_headers)
        return Page(body, lambda p: self.list(limit=limit, page=p, archived=archived, extra_headers=extra_headers))

    def retrieve(self, environment_id: str, *, extra_headers=None) -> Obj:
        return Obj(self._t.request("GET", "/environments/" + _q(environment_id), extra_headers=extra_headers))

    def create(self, *, name: str, base_environment_id: str, init_script: Optional[str] = None, artifact_export: Optional[Dict[str, Any]] = None, config: Optional[Dict[str, Any]] = None, extra_headers=None) -> Obj:
        """Your own environment template on a platform base environment (`is_base` true in list()); init_script
        (<= 32 KiB) runs when a Sandbox is built from it. Needs scope environment:write; an Idempotency-Key is optional (#319).
        Creating the template starts no Sandbox; only Sessions that use it do. `artifact_export`
        ({"storage_binding_id": ..., "prefix": ...}, a readwrite binding) also copies every deliverable to that bucket.
        `config` ({"spec": "1c2g" | "2c4g" | "4c8g" | "8c8g"}, #469) picks the Sandbox spec; omitted = the base's (2c4g)."""
        body = _clean(name=name, base_environment_id=base_environment_id, init_script=init_script, artifact_export=artifact_export, config=config)
        return Obj(self._t.request("POST", "/environments", json_body=body, extra_headers=extra_headers))

    def archive(self, environment_id: str, *, extra_headers=None) -> Obj:
        """#716: no new Session from it any more (its Sessions keep running); listed only with archived="true"/"all"."""
        return Obj(self._t.request("POST", "/environments/" + _q(environment_id) + "/archive", extra_headers=extra_headers))

    def delete(self, environment_id: str, *, extra_headers=None) -> Obj:
        """#716: delete your environment (afterwards 404). Refused (409) while a not archived, not closed Session uses it."""
        return Obj(self._t.request("DELETE", "/environments/" + _q(environment_id), extra_headers=extra_headers))


class SkillVersions(_Res):
    def list(self, skill_id: str, *, limit=None, page=None, extra_headers=None) -> Page:
        body = self._t.request("GET", "/skills/" + _q(skill_id) + "/versions", query=_clean(limit=limit, page=page), extra_headers=extra_headers)
        return Page(body, lambda p: self.list(skill_id, limit=limit, page=p, extra_headers=extra_headers))

    def retrieve(self, skill_id: str, version: str, *, extra_headers=None) -> Obj:
        return Obj(self._t.request("GET", "/skills/" + _q(skill_id) + "/versions/" + _q(version), extra_headers=extra_headers))

    def create(self, skill_id: str, *, file: Any, extra_headers=None) -> Obj:
        """New version of your Skill from a .zip or a single .md (the name in SKILL.md must stay the same)."""
        body, ctype = _skill_form(file, {})
        return Obj(self._t.request("POST", "/skills/" + _q(skill_id) + "/versions", body=body, content_type=ctype, extra_headers=extra_headers))

    def download(self, skill_id: str, version: str, *, extra_headers=None) -> BinaryResponse:
        """The whole version as a ZIP (binary files included)."""
        return self._t.request("GET", "/skills/" + _q(skill_id) + "/versions/" + _q(version) + "/content", extra_headers=extra_headers, raw=True)


def _skill_form(file: Any, fields: Dict[str, str]) -> tuple:
    if isinstance(file, (str, os.PathLike)):
        path = Path(file)
        name, content = path.name, path.read_bytes()
    elif isinstance(file, tuple):
        name, content = file[0], file[1]
    else:
        name, content = Path(getattr(file, "name", "skill.zip")).name, file.read()
    return multipart(fields, name, content, "application/zip" if name.lower().endswith(".zip") else "text/markdown")


class SkillsGithub(_Res):
    def scan(self, *, input: str, extra_headers=None) -> Obj:
        """Skills found in a public GitHub repository (URL, sub-directory URL or owner/repo) at its current commit."""
        return Obj(self._t.request("POST", "/skills/github/scan", json_body={"input": input}, extra_headers=extra_headers))

    def import_(self, *, repo: Dict[str, Any], selected: List[Dict[str, Any]], extra_headers=None) -> Obj:
        """Import the selected scan paths at the scanned commit; each result is created/updated/skipped_duplicate/failed."""
        return Obj(self._t.request("POST", "/skills/github/import", json_body={"repo": repo, "selected": selected}, extra_headers=extra_headers))


class Skills(_Res):
    def __init__(self, t: Transport):
        super().__init__(t)
        self.versions = SkillVersions(t)
        self.github = SkillsGithub(t)

    def retrieve(self, skill_id: str, *, extra_headers=None) -> Obj:
        return Obj(self._t.request("GET", "/skills/" + _q(skill_id), extra_headers=extra_headers))

    def list(self, *, source: Optional[str] = None, limit: Optional[int] = None, page: Optional[str] = None, extra_headers=None) -> Page:
        """Your Skills (default) or the platform presets (source="preset")."""
        body = self._t.request("GET", "/skills", query=_clean(source=source, limit=limit, page=page), extra_headers=extra_headers)
        return Page(body, lambda p: self.list(source=source, limit=limit, page=p, extra_headers=extra_headers))

    def create(self, *, file: Any, display_title: Optional[str] = None, protection_enabled: Optional[bool] = None, extra_headers=None) -> Obj:
        """New Skill from a .zip (a folder zipped; one top directory allowed) or a single .md. Needs scope skill:write.
        Over a limit the API answers 413 SKILL_LIMIT_EXCEEDED with error.limit {name, max, actual}."""
        fields: Dict[str, str] = {}
        if display_title is not None:
            fields["display_title"] = display_title
        if protection_enabled is not None:
            fields["protection_enabled"] = "true" if protection_enabled else "false"
        body, ctype = _skill_form(file, fields)
        return Obj(self._t.request("POST", "/skills", body=body, content_type=ctype, extra_headers=extra_headers))

    def update(self, skill_id: str, *, display_title: Optional[str] = None, protection_enabled: Optional[bool] = None, extra_headers=None) -> Obj:
        body = _clean(display_title=display_title, protection_enabled=protection_enabled)
        return Obj(self._t.request("POST", "/skills/" + _q(skill_id), json_body=body, extra_headers=extra_headers))

    def rollback(self, skill_id: str, *, version: str, extra_headers=None) -> Obj:
        """Make an earlier version the latest again (adds a publication record)."""
        return Obj(self._t.request("POST", "/skills/" + _q(skill_id) + "/rollback", json_body={"version": version}, extra_headers=extra_headers))

    def list_agents(self, skill_id: str, *, extra_headers=None) -> Page:
        """Your Agents whose latest version uses this Skill, with the pinned and latest Skill versions (`outdated`).
        One page holds all of them (next_page is always null)."""
        body = self._t.request("GET", "/skills/" + _q(skill_id) + "/agents", extra_headers=extra_headers)
        return Page(body, lambda p: self.list_agents(skill_id, extra_headers=extra_headers))

    def delete(self, skill_id: str, *, extra_headers=None) -> Obj:
        """Soft delete: Agent versions that pinned it keep working; returns referenced_by_agents."""
        return Obj(self._t.request("DELETE", "/skills/" + _q(skill_id), extra_headers=extra_headers))


class AgentVersions(_Res):
    def list(self, agent_id: str, *, limit: Optional[int] = None, page: Optional[str] = None, extra_headers=None) -> Page:
        body = self._t.request(
            "GET", "/agents/" + _q(agent_id) + "/versions", query=_clean(limit=limit, page=page), extra_headers=extra_headers
        )
        return Page(body, lambda p: self.list(agent_id, limit=limit, page=p, extra_headers=extra_headers))


_UNSET: Any = object()


class Agents(_Res):
    def __init__(self, t: Transport):
        super().__init__(t)
        self.versions = AgentVersions(t)

    def create(
        self,
        *,
        name: str,
        model: Dict[str, Any],
        system: Optional[str] = None,
        description: Optional[str] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        mcp_servers: Optional[List[Dict[str, Any]]] = None,
        skills: Optional[List[Dict[str, Any]]] = None,
        workspace_agents_md: Optional[bool] = None,
        context_management: Optional[List[Dict[str, Any]]] = None,
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> Obj:
        body = _clean(
            name=name,
            model=model,
            system=system,
            description=description,
            tools=tools,
            mcp_servers=mcp_servers,
            skills=skills,
            workspace_agents_md=workspace_agents_md,
            context_management=context_management,
        )
        return Obj(self._t.request("POST", "/agents", json_body=body, extra_headers=extra_headers))

    def update(
        self,
        agent_id: str,
        *,
        version: Optional[int] = None,
        name: Any = _UNSET,
        model: Any = _UNSET,
        system: Any = _UNSET,
        description: Any = _UNSET,
        tools: Any = _UNSET,
        mcp_servers: Any = _UNSET,
        skills: Any = _UNSET,
        workspace_agents_md: Any = _UNSET,
        context_management: Any = _UNSET,
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> Obj:
        """Omitted fields keep their value; None sends null (clears system/description/arrays; for context_management
        null keeps the policy and [] returns to the platform default)."""
        fields = dict(
            name=name,
            model=model,
            system=system,
            description=description,
            tools=tools,
            mcp_servers=mcp_servers,
            skills=skills,
            workspace_agents_md=workspace_agents_md,
            context_management=context_management,
        )
        body: Dict[str, Any] = {k: v for k, v in fields.items() if v is not _UNSET}
        if version is not None:
            body["version"] = version
        return Obj(self._t.request("POST", "/agents/" + _q(agent_id), json_body=body, extra_headers=extra_headers))

    def list(self, *, limit: Optional[int] = None, page: Optional[str] = None, offset: Optional[int] = None, q: Optional[str] = None, order: Optional[str] = None, extra_headers=None) -> Page:
        """q: name or ID contains this text (case-insensitive). order: 'desc' (default, newest first) or 'asc'.
        offset: rows to skip (page by number, not with page); `.total_count` is the filtered total."""
        body = self._t.request("GET", "/agents", query=_clean(limit=limit, page=page, offset=offset, q=q, order=order), extra_headers=extra_headers)
        return Page(body, lambda p: self.list(limit=limit, page=p, q=q, order=order, extra_headers=extra_headers))

    def retrieve(self, agent_id: str, *, version: Optional[int] = None, extra_headers=None) -> Obj:
        return Obj(
            self._t.request("GET", "/agents/" + _q(agent_id), query=_clean(version=version), extra_headers=extra_headers)
        )


class Files(_Res):
    def upload(self, *, file: Any, expires_in_seconds: Optional[int] = None, extra_headers=None) -> Obj:
        """`file` is a path (str/Path), a binary file object with a name, or a (filename, bytes) tuple."""
        if isinstance(file, (str, os.PathLike)):
            path = Path(file)
            name, content = path.name, path.read_bytes()
        elif isinstance(file, tuple):
            name, content = file[0], file[1]
        else:
            name, content = Path(getattr(file, "name", "upload.csv")).name, file.read()
        mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
        fields = {} if expires_in_seconds is None else {"expires_in_seconds": str(int(expires_in_seconds))}
        body, ctype = multipart(fields, name, content, mime)
        return Obj(self._t.request("POST", "/files", body=body, content_type=ctype, extra_headers=extra_headers))

    def list(
        self, *, scope_id: Optional[str] = None, after_id: Optional[str] = None, limit: Optional[int] = None, own_key: Optional[bool] = None, extra_headers=None
    ) -> FilePage:
        """own_key=True: only the files the calling API key pays for."""
        own = None if own_key is None else ("true" if own_key else "false")
        body = self._t.request(
            "GET", "/files", query=_clean(scope_id=scope_id, after_id=after_id, limit=limit, own_key=own), extra_headers=extra_headers
        )
        return FilePage(body, lambda a: self.list(scope_id=scope_id, after_id=a, limit=limit, own_key=own_key, extra_headers=extra_headers))

    def retrieve_metadata(self, file_id: str, *, extra_headers=None) -> Obj:
        return Obj(self._t.request("GET", "/files/" + _q(file_id), extra_headers=extra_headers))

    def usage(self, *, extra_headers=None) -> Obj:
        """#544: bytes the caller's key stores against its total (`used_bytes`, `file_count`, `limit_bytes`)."""
        return Obj(self._t.request("GET", "/files/usage", extra_headers=extra_headers))

    def delete(self, file_id: str, *, extra_headers=None) -> Obj:
        """#550: delete an upload, an import or a Session output file (afterwards 404; mounted copies keep working)."""
        return Obj(self._t.request("DELETE", "/files/" + _q(file_id), extra_headers=extra_headers))

    def download(self, file_id: str, *, extra_headers=None) -> BinaryResponse:
        return self._t.request("GET", "/files/" + _q(file_id) + "/content", extra_headers=extra_headers, raw=True)

    def import_(self, *, storage_binding_id: str, path: str, idempotency_key: Optional[str] = None, expires_in_seconds: Optional[int] = None, extra_headers=None) -> Obj:
        """Copies one object (<= 10 MiB, `path` relative to the binding's prefix) into an ordinary input File (#164)."""
        body = _clean(storage_binding_id=storage_binding_id, path=path, expires_in_seconds=expires_in_seconds)
        return Obj(self._t.request("POST", "/files/import", json_body=body, extra_headers={**(extra_headers or {}), **_key(idempotency_key)}))


    def retry_export(self, file_id: str, *, extra_headers=None) -> Obj:
        """Queues a failed export of a deliverable to the project bucket again (#164 P3); see `file.export`."""
        return Obj(self._t.request("POST", "/files/" + _q(file_id) + "/export", extra_headers=extra_headers))


class Uploads(_Res):
    """#518 chunked upload: a large file in parts, each a short request (create, upload_part ..., complete -> File)."""

    def create(self, *, filename: str, size_bytes: int, sha256: Optional[str] = None, expires_in_seconds: Optional[int] = None, idempotency_key: Optional[str] = None, extra_headers=None) -> Obj:
        body = _clean(filename=filename, size_bytes=size_bytes, sha256=sha256, expires_in_seconds=expires_in_seconds)
        return Obj(self._t.request("POST", "/uploads", json_body=body, extra_headers={**(extra_headers or {}), **_key(idempotency_key)}))

    def upload_part(self, upload_id: str, part_number: int, data: bytes, *, extra_headers=None) -> Obj:
        """Part `part_number` (from 1) is `part_size` bytes of the file (the last one the rest); sending it again replaces it."""
        headers = {"x-part-sha256": hashlib.sha256(data).hexdigest(), **(extra_headers or {})}
        return Obj(self._t.request("PUT", "/uploads/" + _q(upload_id) + "/parts/" + str(int(part_number)), body=bytes(data), content_type="application/octet-stream", extra_headers=headers))

    def complete(self, upload_id: str, *, extra_headers=None) -> Obj:
        """Assembles the parts and returns the File (the same as files.upload); calling it again returns the same File."""
        return Obj(self._t.request("POST", "/uploads/" + _q(upload_id) + "/complete", extra_headers=extra_headers))

    def retrieve(self, upload_id: str, *, extra_headers=None) -> Obj:
        return Obj(self._t.request("GET", "/uploads/" + _q(upload_id), extra_headers=extra_headers))

    def cancel(self, upload_id: str, *, extra_headers=None) -> Obj:
        return Obj(self._t.request("DELETE", "/uploads/" + _q(upload_id), extra_headers=extra_headers))

    def upload_file(self, file: Any, *, expires_in_seconds: Optional[int] = None, extra_headers=None) -> Obj:
        """Uploads a local file (path) of up to 512 MiB in parts and returns its File; parts are read one at a time."""
        path = Path(file)
        size = path.stat().st_size
        digest = hashlib.sha256()
        with path.open("rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                digest.update(chunk)
        up = self.create(filename=path.name, size_bytes=size, sha256=digest.hexdigest(), expires_in_seconds=expires_in_seconds, extra_headers=extra_headers)
        with path.open("rb") as f:
            for n in range(1, int(up.part_count) + 1):
                self.upload_part(up.id, n, f.read(int(up.part_size)), extra_headers=extra_headers)
        return self.complete(up.id, extra_headers=extra_headers)


class StorageBindings(_Res):
    """A project's own US3 bucket + prefix (#164). Project members manage them (file:write, #548); what a binding may do
    is what its US3 token can do (probed); the credential is write-only and never returned."""

    def list(self, *, extra_headers=None) -> Obj:
        return Obj(self._t.request("GET", "/storage_bindings", extra_headers=extra_headers))

    def retrieve(self, binding_id: str, *, extra_headers=None) -> Obj:
        return Obj(self._t.request("GET", "/storage_bindings/" + _q(binding_id), extra_headers=extra_headers))

    def create(
        self, *, name: str, endpoint: str, bucket: str, access_key: str, secret_key: str, idempotency_key: Optional[str] = None,
        prefix: Optional[str] = None, purpose: str = "read", extra_headers=None,
    ) -> Obj:
        body = _clean(name=name, endpoint=endpoint, bucket=bucket, prefix=prefix, purpose=purpose, access_key=access_key, secret_key=secret_key)
        return Obj(self._t.request("POST", "/storage_bindings", json_body=body, extra_headers={**(extra_headers or {}), **_key(idempotency_key)}))

    def delete(self, binding_id: str, *, extra_headers=None) -> Obj:
        return Obj(self._t.request("DELETE", "/storage_bindings/" + _q(binding_id), extra_headers=extra_headers))

    def update_credentials(
        self, binding_id: str, *, access_key: str, secret_key: str, purpose: Optional[str] = None, idempotency_key: Optional[str] = None, extra_headers=None,
    ) -> Obj:
        """#548: a new US3 token for the binding (after the old one expired), probed again."""
        body = _clean(access_key=access_key, secret_key=secret_key, purpose=purpose)
        return Obj(self._t.request("POST", "/storage_bindings/" + _q(binding_id) + "/credentials", json_body=body, extra_headers={**(extra_headers or {}), **_key(idempotency_key)}))

    def objects(self, binding_id: str, *, prefix: Optional[str] = None, page: Optional[str] = None, extra_headers=None) -> Page:
        """One directory level under the binding's prefix (directories first); `prefix` is relative and ends with '/'."""
        body = self._t.request("GET", "/storage_bindings/" + _q(binding_id) + "/objects", query=_clean(prefix=prefix, page=page), extra_headers=extra_headers)
        return Page(body, lambda p: self.objects(binding_id, prefix=prefix, page=p, extra_headers=extra_headers))

    def references(self, binding_id: str, *, extra_headers=None) -> Obj:
        """#552: the environments exporting artifacts to it and the unarchived Sessions mounting it (newest 100 each)."""
        return Obj(self._t.request("GET", "/storage_bindings/" + _q(binding_id) + "/references", extra_headers=extra_headers))


class SessionResources(_Res):
    def add(
        self, session_id: str, *, type: str = "file", file_id: str, mount_path: Optional[str] = None, extra_headers=None
    ) -> Obj:
        body = _clean(type=type, file_id=file_id, mount_path=mount_path)
        return Obj(
            self._t.request("POST", "/sessions/" + _q(session_id) + "/resources", json_body=body, extra_headers=extra_headers)
        )

    def list(self, session_id: str, *, limit: Optional[int] = None, page: Optional[str] = None, extra_headers=None) -> Page:
        body = self._t.request(
            "GET", "/sessions/" + _q(session_id) + "/resources", query=_clean(limit=limit, page=page), extra_headers=extra_headers
        )
        return Page(body, lambda p: self.list(session_id, limit=limit, page=p, extra_headers=extra_headers))


class SessionTasks(_Res):
    """#763: the command tasks of a Session (the Agent's bash calls). Created only by the Agent; cancel is asynchronous:
    a `running` answer with `cancel_requested_at` means re-read it later with retrieve()."""

    def list(self, session_id: str, *, state: Optional[str] = None, limit: Optional[int] = None, page: Optional[str] = None, extra_headers=None) -> Page:
        body = self._t.request(
            "GET", "/sessions/" + _q(session_id) + "/tasks", query=_clean(state=state, limit=limit, page=page), extra_headers=extra_headers
        )
        return Page(body, lambda p: self.list(session_id, state=state, limit=limit, page=p, extra_headers=extra_headers))

    def retrieve(self, session_id: str, task_id: str, *, extra_headers=None) -> Obj:
        return Obj(self._t.request("GET", "/sessions/" + _q(session_id) + "/tasks/" + _q(task_id), extra_headers=extra_headers))

    def cancel(self, session_id: str, task_id: str, *, extra_headers=None) -> Obj:
        return Obj(self._t.request("POST", "/sessions/" + _q(session_id) + "/tasks/" + _q(task_id) + "/cancel", extra_headers=extra_headers))


class SessionEvents(_Res):
    def send(self, session_id: str, *, events: List[Dict[str, Any]], extra_headers=None) -> Obj:
        return Obj(
            self._t.request(
                "POST", "/sessions/" + _q(session_id) + "/events", json_body={"events": events}, extra_headers=extra_headers
            )
        )

    def list(
        self,
        session_id: str,
        *,
        order: Optional[str] = None,
        types: Optional[List[str]] = None,
        limit: Optional[int] = None,
        page: Optional[str] = None,
        extra_headers=None,
    ) -> Page:
        body = self._t.request(
            "GET",
            "/sessions/" + _q(session_id) + "/events",
            query=_clean(order=order, types=types, limit=limit, page=page),
            extra_headers=extra_headers,
        )
        return Page(
            body, lambda p: self.list(session_id, order=order, types=types, limit=limit, page=p, extra_headers=extra_headers)
        )

    def stream(self, session_id: str, *, read_timeout: float = 60.0) -> EventStream:
        return EventStream(self._t, session_id, read_timeout=read_timeout)


class SessionTurns(_Res):
    def retrieve(self, session_id: str, input_event_id: str, *, wait_ms: int = 0) -> Obj:
        """Read the service's current result for one accepted input."""
        path = "/sessions/" + _q(session_id) + "/turns/" + _q(input_event_id)
        return Obj(self._t.request("GET", path, query={"wait_ms": wait_ms}))

    def start(self, session_id: str, *, read_timeout: float = 30.0, buffer: int = 10000) -> Turn:
        """Optional helper: `with client.sessions.turns.start(sid) as turn: turn.send(text);
        result = turn.wait(timeout=600)`. The stream is opened before sending; see mvpp._turns."""
        return Turn(self._t, session_id, read_timeout=read_timeout, buffer=buffer)


class CloseResult:
    """status: closed (cleanup confirmed) | closing (accepted, cleanup not confirmed yet) | timeout.
    `errors` are Session-level session.error payloads seen while closing (e.g. RESOURCE_STOP_UNCONFIRMED)."""

    def __init__(self, status: str, errors: List[Dict[str, Any]]):
        self.status = status
        self.errors = errors

    def __repr__(self) -> str:
        return f"CloseResult(status={self.status!r}, errors={len(self.errors)})"


class Credentials(_Res):
    def list(self, vault_id: str, *, extra_headers=None) -> Obj:
        return Obj(self._t.request("GET", "/vaults/" + _q(vault_id) + "/credentials", extra_headers=extra_headers))

    def create(self, vault_id: str, *, display_name: str, mcp_server_url: str, auth: Dict[str, Any], extra_headers=None) -> Obj:
        return Obj(self._t.request("POST", "/vaults/" + _q(vault_id) + "/credentials", json_body=dict(display_name=display_name, mcp_server_url=mcp_server_url, auth=auth), extra_headers=extra_headers))

    def update(self, vault_id: str, credential_id: str, *, display_name: Any = _UNSET, auth: Any = _UNSET, extra_headers=None) -> Obj:
        body = {k: v for k, v in dict(display_name=display_name, auth=auth).items() if v is not _UNSET}
        return Obj(self._t.request("POST", "/vaults/" + _q(vault_id) + "/credentials/" + _q(credential_id), json_body=body, extra_headers=extra_headers))

    def delete(self, vault_id: str, credential_id: str, *, extra_headers=None) -> Obj:
        return Obj(self._t.request("DELETE", "/vaults/" + _q(vault_id) + "/credentials/" + _q(credential_id), extra_headers=extra_headers))


class Vaults(_Res):
    def __init__(self, t: Transport):
        super().__init__(t)
        self.credentials = Credentials(t)

    def list(self, *, extra_headers=None) -> Obj:
        return Obj(self._t.request("GET", "/vaults", extra_headers=extra_headers))

    def retrieve(self, vault_id: str, *, extra_headers=None) -> Obj:
        return Obj(self._t.request("GET", "/vaults/" + _q(vault_id), extra_headers=extra_headers))

    def create(self, *, name: str, extra_headers=None) -> Obj:
        return Obj(self._t.request("POST", "/vaults", json_body={"name": name}, extra_headers=extra_headers))

    def delete(self, vault_id: str, *, extra_headers=None) -> Obj:
        return Obj(self._t.request("DELETE", "/vaults/" + _q(vault_id), extra_headers=extra_headers))


class McpDirectory(_Res):
    def __init__(self, t: Transport, path: str):
        super().__init__(t)
        self.path = path

    def list(self, *, extra_headers=None) -> Obj:
        return Obj(self._t.request("GET", self.path, extra_headers=extra_headers))


class Mcp(_Res):
    def probe(self, *, url: str, credential_id: Optional[str] = None, extra_headers=None) -> Obj:
        return Obj(self._t.request("POST", "/mcp_probe", json_body=_clean(url=url, credential_id=credential_id), extra_headers=extra_headers))


class Sessions(_Res):
    def __init__(self, t: Transport):
        super().__init__(t)
        self.resources = SessionResources(t)
        self.tasks = SessionTasks(t)
        self.events = SessionEvents(t)
        self.turns = SessionTurns(t)

    def archive(self, session_id: str, *, idempotency_key: Optional[str] = None, wait: bool = True, timeout: float = 120.0) -> CloseResult:
        """Send user.archive (the user-only end of a Session; read-only afterwards, kept for the archive retention) and,
        with wait, poll until it is archived (closed). Environment cleanup that is not yet confirmed is reported in
        `errors` but no longer holds the Session in closing. Reversible with unarchive()."""
        return self._end(session_id, "user.archive", idempotency_key, wait, timeout)

    def unarchive(self, session_id: str, *, idempotency_key: Optional[str] = None, extra_headers=None) -> Obj:
        """Send user.unarchive: the Session accepts messages again (its next message prepares a new environment)."""
        return self._event(session_id, "user.unarchive", idempotency_key, extra_headers)

    def interrupt(self, session_id: str, *, idempotency_key: Optional[str] = None, target_input_event_id: Optional[str] = None, extra_headers=None) -> Obj:
        """Send user.interrupt (default: the current input). Accepted is not stopped: follow the input to cancelled.
        The Session stays open; it is not archive/close."""
        event: Dict[str, Any] = _clean(type="user.interrupt", target_input_event_id=target_input_event_id)
        body = self._t.request("POST", "/sessions/" + _q(session_id) + "/events", json_body={"events": [event]}, extra_headers={**(extra_headers or {}), **_key(idempotency_key)})
        return Obj(body["data"][0])

    def retry_environment(self, session_id: str, *, idempotency_key: Optional[str] = None, extra_headers=None) -> Obj:
        """Send user.environment_retry after ENVIRONMENT_RETRY_REQUIRED (repeated environment failures)."""
        return self._event(session_id, "user.environment_retry", idempotency_key, extra_headers)

    def _event(self, session_id: str, type_: str, idempotency_key: Optional[str], extra_headers=None) -> Obj:
        body = self._t.request("POST", "/sessions/" + _q(session_id) + "/events", json_body={"events": [{"type": type_}]}, extra_headers={**(extra_headers or {}), **_key(idempotency_key)})
        return Obj(body["data"][0])

    def close(self, session_id: str, *, idempotency_key: Optional[str] = None, wait: bool = True, timeout: float = 120.0) -> CloseResult:
        """Send user.close (alias of user.archive since 2026-11-02) and, with wait, poll until archived (closed).
        A timeout is reported, never treated as closed."""
        return self._end(session_id, "user.close", idempotency_key, wait, timeout)

    def _end(self, session_id: str, type_: str, idempotency_key: Optional[str], wait: bool, timeout: float) -> CloseResult:
        self._t.request("POST", "/sessions/" + _q(session_id) + "/events", json_body={"events": [{"type": type_}]}, extra_headers=_key(idempotency_key))
        deadline = _time.monotonic() + timeout
        status = "closing"
        while wait:
            status = self.retrieve(session_id).status
            if status == "closed" or _time.monotonic() > deadline:
                break
            _time.sleep(0.5)
        errors = [
            e.model_dump(mode="json")["error"]
            for e in self.events.list(session_id, types=["session.error"], order="asc", limit=100)
            if e.get("input_event_id") is None
        ]
        if status != "closed":
            status = "timeout" if wait else "closing"
        return CloseResult(status, errors)

    def create(
        self,
        *,
        agent: Any,
        environment_id: str,
        title: Optional[str] = None,
        resources: Optional[List[Dict[str, Any]]] = None,
        vault_ids: Optional[List[str]] = None,
        model: Optional[Dict[str, Any]] = None,
        extra_headers=None,
    ) -> Obj:
        body = _clean(agent=agent, environment_id=environment_id, title=title, resources=resources, vault_ids=vault_ids, model=model)
        return Obj(self._t.request("POST", "/sessions", json_body=body, extra_headers=extra_headers))

    def retrieve(self, session_id: str, *, extra_headers=None) -> Obj:
        return Obj(self._t.request("GET", "/sessions/" + _q(session_id), extra_headers=extra_headers))

    def usage(self, session_id: str, *, extra_headers=None) -> Obj:
        return Obj(self._t.request("GET", "/sessions/" + _q(session_id) + "/usage", extra_headers=extra_headers))

    def trace_links(self, session_id: str, *, extra_headers=None) -> Obj:
        return Obj(self._t.request("GET", "/sessions/" + _q(session_id) + "/trace_links", extra_headers=extra_headers))

    def observability(self, session_id: str, *, extra_headers=None) -> Obj:
        """Read-only per-input timing/model/tool projection (protocol 02 §7.12); owner only."""
        return Obj(self._t.request("GET", "/sessions/" + _q(session_id) + "/observability", extra_headers=extra_headers))

    def list(
        self,
        *,
        limit: Optional[int] = None,
        page: Optional[str] = None,
        offset: Optional[int] = None,
        agent_id: Optional[str] = None,
        archived: Optional[str] = None,
        environment_id: Optional[str] = None,
        q: Optional[str] = None,
        order: Optional[str] = None,
        status: Optional[List[str]] = None,
        extra_headers=None,
    ) -> Page:
        """archived: None/'false' (default: not archived), 'true' (archived only) or 'all'. environment_id: that environment's Sessions.
        q: title or ID contains this text. order: 'desc' (default) or 'asc'. status: e.g. ['idle', 'requires_action'].
        offset: rows to skip (page by number, not with page); `.total_count` is the filtered total."""
        query = _clean(limit=limit, page=page, offset=offset, agent_id=agent_id, archived=archived, environment_id=environment_id, q=q, order=order, status=status)
        body = self._t.request("GET", "/sessions", query=query, extra_headers=extra_headers)
        return Page(body, lambda p: self.list(limit=limit, page=p, agent_id=agent_id, archived=archived, environment_id=environment_id, q=q, order=order, status=status, extra_headers=extra_headers))

def _env(name: str) -> Optional[str]:
    """MANAGED_AGENTS_<name>, falling back to the legacy MVPP_<name>; an empty value counts as unset."""
    return os.environ.get("MANAGED_AGENTS_" + name) or os.environ.get("MVPP_" + name) or None


class Usage(_Res):
    """#544 P5 usage statistics (`GET /v1/usage`): model tokens, Sandbox seconds, Sessions and turns per day or hour.

    `from_` / `to` are ISO 8601 times (`from_` because `from` is a Python keyword); `interval` is "day" or "hour",
    `group_by` "none" | "model" | "agent" | "key" | "user", `scope` "self" | "project". Never amounts.
    """

    @staticmethod
    def _query(from_, to, interval, group_by, scope) -> Dict[str, Any]:
        return _clean(**{"from": from_, "to": to, "interval": interval, "group_by": group_by, "scope": scope})

    def get(
        self, *, from_: Optional[str] = None, to: Optional[str] = None, interval: Optional[str] = None, group_by: Optional[str] = None,
        scope: Optional[str] = None, extra_headers=None,
    ) -> Obj:
        return Obj(self._t.request("GET", "/usage", query=self._query(from_, to, interval, group_by, scope), extra_headers=extra_headers))

    def export(
        self, *, from_: Optional[str] = None, to: Optional[str] = None, interval: Optional[str] = None, group_by: Optional[str] = None,
        scope: Optional[str] = None, extra_headers=None,
    ) -> BinaryResponse:
        """The same query as CSV (UTF-8 with a BOM), one row per bucket and group (`GET /v1/usage/export`)."""
        return self._t.request("GET", "/usage/export", query=self._query(from_, to, interval, group_by, scope), extra_headers=extra_headers, raw=True)


class Client:
    """Client. `timeout` is the per-request HTTP timeout (not a business deadline).

    Arguments win over the environment: MANAGED_AGENTS_API_KEY, MANAGED_AGENTS_API_URL and MANAGED_AGENTS_CA_FILE, then
    the legacy MVPP_* names (#481). There is no built-in API address: without base_url or one of the variables the client
    refuses to start.

    TLS is always verified. For an entry signed by a private CA pass `ca_file` (PEM; also read from the variables above) or a
    ready `ssl_context`; there is no option to disable verification."""

    def __init__(
        self,
        *,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        timeout: float = 30.0,
        max_retries: int = 2,
        ca_file: Optional[str] = None,
        ssl_context: Optional[_ssl.SSLContext] = None,
    ):
        api_key = api_key or _env("API_KEY")
        if not api_key:
            raise ValueError("api_key is required (or MANAGED_AGENTS_API_KEY)")
        base_url = base_url or _env("API_URL")
        if not base_url:
            raise ValueError("base_url is required (or MANAGED_AGENTS_API_URL)")
        base_url = base_url.rstrip("/")
        ca_file = ca_file or _env("CA_FILE")
        if ca_file and ssl_context is not None:
            raise ValueError("pass either ca_file or ssl_context")
        if ssl_context is not None and (ssl_context.verify_mode != _ssl.CERT_REQUIRED or not ssl_context.check_hostname):
            raise ValueError("ssl_context must verify certificates and host names")
        if ca_file:
            ssl_context = _ssl.create_default_context(cafile=ca_file)
        self._transport = Transport(api_key, base_url, timeout, max_retries, ssl_context)
        self.models = Models(self._transport)
        self.environments = Environments(self._transport)
        self.skills = Skills(self._transport)
        self.agents = Agents(self._transport)
        self.files = Files(self._transport)
        self.uploads = Uploads(self._transport)
        self.sessions = Sessions(self._transport)
        self.mcp_servers = McpDirectory(self._transport, "/mcp_servers")
        self.mcp_presets = McpDirectory(self._transport, "/mcp_presets")
        self.mcp = Mcp(self._transport)
        self.vaults = Vaults(self._transport)
        self.storage_bindings = StorageBindings(self._transport)
        self.usage = Usage(self._transport)
