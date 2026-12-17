"""Read-only Product Owner/Chief workspace; execution still uses role_context."""

import json
from typing import Literal

from pydantic import BaseModel, Field

from .models import Project
from .organization import Identifier, ProjectQuery
from .taskstore import TaskStore


class ProjectionQuery(ProjectQuery):
    section: Literal["roadmap", "responsibilities", "tasks", "communications", "evidence", "principals"] = "roadmap"
    milestone_id: Identifier | None = None
    after: str = Field(default="", max_length=512)
    limit: int = Field(default=20, ge=1, le=20)


class ProjectionResult(BaseModel):
    project: Project
    active_milestone: dict | None
    items: list[dict]
    next_cursor: str | None


SECTIONS = {
    "roadmap": ("milestones", "milestone_id", " AND lifecycle = 'v2'"),
    "responsibilities": ("engineering_responsibilities", "responsibility_id", ""),
    "tasks": ("tasks", "task_id", " AND milestone_id IN (SELECT milestone_id FROM milestones WHERE project_id = tasks.project_id AND lifecycle = 'v2')"),
    "communications": ("communications", "printf('%s/%s', created_at, communication_id)", ""),
    "evidence": ("milestone_verification_evidence", "evidence_id", ""),
}

ACTIONS = {"planning": "Plan and delegate work", "work": "Produce and submit the exact deliverable",
           "review": "Review the bound deliverable", "consolidation": "Consolidate accepted deliverables",
           "acceptance": "Review and decide the exact evidence revision"}


def project_projection(org, principal, params):
    org._authorize(principal, {"product_owner", "chief_engineer"}, params.project_id)
    pid, mid = params.project_id, params.milestone_id
    conn = org._conn
    with org._transaction(write=False):
        project = org._project(pid)
        if mid:
            org._milestone(pid, mid)
        suspended = project.metadata.get("execution_suspended")

        def waiting(row):
            if row["state"] not in {"assigned", "acknowledged"}:
                return {"waiting_reason": "Responsibility is closed", "next_action": "None"}
            target = org._principals.get(row["owner_id"])
            if target is None or target.role != row["owner_role"] or pid not in target.projects:
                return {"waiting_reason": "Assigned principal is not configured for this project", "next_action": "Chief Engineer: explicitly transfer the responsibility"}
            if suspended:
                return {"waiting_reason": "Project execution is suspended", "next_action": "Product Owner: resume execution"}
            action = "Acknowledge assignment" if row["state"] == "assigned" else ACTIONS.get(row["kind"], "Review the bound engineering package")
            return {"waiting_reason": f"Waiting for {row['owner_id']}", "next_action": f"{row['owner_id']}: {action}"}

        def activation(row):
            activation = conn.execute(
                "SELECT activation_id, status, principal_id, role, endpoint_key, model, session_id, "
                "created_at, updated_at, sent_at, completed_at, outcome "
                "FROM v2_activations WHERE project_id = ? AND responsibility_id = ? "
                "ORDER BY created_at DESC, activation_id DESC LIMIT 1",
                (pid, row["responsibility_id"]),
            ).fetchone()
            return dict(activation) if activation else None

        def roadmap(row):
            milestone = TaskStore._row_to_milestone(row)
            deps = org._dependencies(milestone.milestone_id)
            opened = conn.execute("SELECT * FROM engineering_responsibilities WHERE project_id=? AND milestone_id=? AND state IN ('assigned','acknowledged') ORDER BY created_at, responsibility_id LIMIT 1", (pid, row["milestone_id"])).fetchone()
            status = milestone.status
            wait = {"waiting_reason": "", "next_action": "None"}
            display = status
            if suspended and status not in {"cancelled", "accepted"}:
                display = "suspended"
                wait = {"waiting_reason": "Project execution is suspended", "next_action": "Product Owner: resume execution"}
            elif opened:
                wait = waiting(opened)
                if wait["waiting_reason"].startswith("Assigned principal"):
                    display = "blocked"
            elif status in {"planned", "ready"}:
                blocked = any(not conn.execute("SELECT 1 FROM milestones WHERE project_id=? AND milestone_id=? AND lifecycle='v2' AND status='accepted'", (pid, dep)).fetchone() for dep in deps)
                display = "blocked" if blocked else status
                wait = {"waiting_reason": "Dependencies not accepted" if blocked else "Awaiting Chief Engineer direction",
                        "next_action": "Accept predecessor milestones" if blocked else "Chief Engineer: review and initiate when ready"}
            elif status == "verification":
                wait = {"waiting_reason": "Awaiting verified integration or milestone checks", "next_action": "Approving Chief Engineer: verify the approved package"}
            progress = dict(conn.execute("SELECT state, count(*) FROM tasks WHERE project_id=? AND milestone_id=? GROUP BY state", (pid, row["milestone_id"])).fetchall())
            return {"milestone": milestone.model_dump(mode="json"), "display_status": display, "depends_on": deps,
                    "task_counts": progress, **wait}

        active = conn.execute("SELECT * FROM milestones WHERE project_id=? AND lifecycle='v2' AND status IN ('planning','executing','engineering_review','verification','awaiting_operator_acceptance')", (pid,)).fetchone()
        cursor = None
        if params.section == "principals":
            values = sorted((p.principal_id, p.role) for p in org._principals.values()
                            if pid in p.projects and p.principal_id > params.after)
            items = [{"principal_id": owner, "role": role} for owner, role in values[:params.limit]]
            if len(values) > params.limit:
                cursor = values[params.limit - 1][0]
        else:
            table, key, extra = SECTIONS[params.section]
            items = []
            filters = " AND milestone_id = ?" if mid else ""
            rows = conn.execute(f"SELECT *, {key} AS page_key FROM {table} WHERE project_id = ?{filters}{extra} AND {key} > ? ORDER BY {key} LIMIT ?",
                                (pid, *((mid,) if mid else ()), params.after, params.limit + 1)).fetchall()
            if len(rows) > params.limit:
                cursor = rows[params.limit - 1]["page_key"]
            for row in rows[:params.limit]:
                item = dict(row)
                item.pop("page_key")
                if params.section == "roadmap":
                    item = roadmap(row)
                elif params.section == "responsibilities":
                    item = {"responsibility": item, "activation": activation(row), **waiting(row)}
                elif params.section == "communications":
                    item = org._communication(pid, row["communication_id"]).model_dump(mode="json")
                    item.pop("idempotency_key", None)
                elif params.section == "tasks":
                    task_id = row["task_id"]
                    r = conn.execute("SELECT * FROM engineering_responsibilities WHERE project_id=? AND task_id=? AND state IN ('assigned','acknowledged')", (pid, task_id)).fetchone()
                    submissions = [dict(s) for s in conn.execute("SELECT * FROM deliverable_submissions WHERE task_id=? ORDER BY revision DESC LIMIT 20", (task_id,))]
                    decisions = [decision.model_dump(mode="json") for s in submissions if (decision := org._decision(s["submission_id"]))]
                    integrations = [dict(i) for i in conn.execute("SELECT i.status,i.integration_id,i.merged_commit,v.candidate_commit,v.submission_id FROM v2_integration_intents v JOIN integrations i USING(integration_id) WHERE v.project_id=? AND v.task_id=? ORDER BY v.updated_at DESC LIMIT 20", (pid, task_id))]
                    item = {"task": TaskStore._row_to_task(row).model_dump(mode="json"), "submissions": submissions, "decisions": decisions, "integrations": integrations}
                    if r:
                        item.update(responsibility=dict(r), activation=activation(r), **waiting(r))
                    elif row["state"] == "AWAITING_INTEGRATION":
                        item.update(waiting_reason="Manager accepted the deliverable; Git landing is not yet verified", next_action="Chief Engineer: review the consolidated package and authorize integration")
                    elif row["state"] == "COMPLETED":
                        item.update(waiting_reason="Verified Git landing recorded", next_action="See milestone verification and Product Owner acceptance")
                else:
                    e = org._evidence(pid, row["evidence_id"], row["evidence_revision"])
                    r = conn.execute("SELECT * FROM engineering_responsibilities WHERE project_id=? AND evidence_id=? AND evidence_revision=? AND kind='acceptance' ORDER BY created_at DESC LIMIT 1", (pid, e.evidence_id, e.evidence_revision)).fetchone()
                    d = conn.execute("SELECT * FROM milestone_acceptance_decisions WHERE project_id=? AND evidence_id=? AND evidence_revision=?", (pid, e.evidence_id, e.evidence_revision)).fetchone()
                    item = {"evidence": e.model_dump(mode="json"), "package": org._package(pid, e.package_id, e.package_revision).model_dump(mode="json"),
                            "milestone": org._milestone(pid, e.milestone_id).model_dump(mode="json"), "responsibility": dict(r) if r else None,
                            "decision": {**dict(d), "reopen_task_ids": json.loads(d["reopen_task_ids"])} if d else None}
                items.append(item)
        return ProjectionResult(project=project, active_milestone=roadmap(active) if active else None,
                                items=items, next_cursor=cursor)
