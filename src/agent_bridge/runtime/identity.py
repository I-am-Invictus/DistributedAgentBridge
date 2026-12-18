"""Server-controlled engineering credential bindings and authorization."""

from dataclasses import dataclass
import json
import os
import stat


ROLES = frozenset({"product_owner", "chief_engineer", "engineering_manager", "worker", "runtime_service"})


@dataclass(frozen=True)
class EngineeringPrincipal:
    principal_id: str
    role: str
    projects: frozenset[str]

    def __post_init__(self):
        if not isinstance(self.principal_id, str) or not self.principal_id.strip():
            raise ValueError("principal_id must be non-empty")
        if self.role not in ROLES:
            raise ValueError("unknown engineering role")
        if not isinstance(self.projects, frozenset) or any(not isinstance(p, str) or not p.strip() for p in self.projects):
            raise ValueError("projects must be explicit non-empty project identifiers")

    def grant_project(self, project_id: str) -> None:
        """Apply a durable, runtime-approved project grant in place.

        Principal objects are shared by the runtime transport and organization
        layers.  Keeping the object identity while extending its server-owned
        project set makes a provisioning grant immediately visible at every
        authorization boundary without exposing or rewriting credentials.
        """
        if not isinstance(project_id, str) or not project_id.strip():
            raise ValueError("project_id must be non-empty")
        object.__setattr__(self, "projects", frozenset((*self.projects, project_id.strip())))

    def revoke_project(self, project_id: str) -> None:
        """Remove a server-controlled project grant without changing credentials."""
        object.__setattr__(self, "projects", frozenset(p for p in self.projects if p != project_id))


def authorize(principal: EngineeringPrincipal, *, roles: frozenset[str], project_id: str,
              assignment_owner: str | None = None) -> None:
    if (principal.role not in roles or project_id not in principal.projects
            or (assignment_owner is not None and principal.principal_id != assignment_owner)):
        raise PermissionError("principal is not authorized for this operation and project")


def load_principal_tokens(path: str) -> dict[str, EngineeringPrincipal]:
    """Load an operator-owned, owner-only JSON credential file at startup."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError("principal credentials must be an owner-only regular file")
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            fd = -1
            entries = json.load(stream)
    finally:
        if fd != -1:
            os.close(fd)
    if not isinstance(entries, list):
        raise ValueError("principal credentials must be a list")
    bindings = {}
    principal_ids = set()
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {"token", "principal_id", "role", "projects"}:
            raise ValueError("invalid principal credential entry")
        token, projects = entry["token"], entry["projects"]
        if not isinstance(token, str) or not token.isascii() or not token.strip() or token != token.strip() or token in bindings:
            raise ValueError("principal tokens must be distinct non-empty strings")
        if not isinstance(projects, list) or any(not isinstance(p, str) for p in projects):
            raise ValueError("principal projects must be a list")
        principal = EngineeringPrincipal(entry["principal_id"], entry["role"], frozenset(projects))
        if principal.principal_id in principal_ids:
            raise ValueError("principal identifiers must be unique")
        principal_ids.add(principal.principal_id)
        bindings[token] = principal
    return bindings
