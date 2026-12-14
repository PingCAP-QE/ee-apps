"""Azure-only durable day rounds and exact operation receipts.

Account guard -> round -> sorted members/tasks is the lock order. HTTP belongs
in runner, outside these transactions. The account high-water mark outlives GC.
"""

import hashlib
import json
import re
import threading
import uuid
from contextlib import contextmanager
from datetime import date, timedelta

from sqlalchemy import and_, case, or_, select, text, tuple_

from cost_insight.utilization import azure, policy, store
from cost_insight.utilization.schema import azure_members, azure_operations, machines, tasks

PREFIX = "azure-util-round:"
ALLOCATOR = "azure-util-round-sequence:" + azure.ACCOUNT_ID
_HISTORICAL = object()


class Expired(RuntimeError):
    pass


class Fenced(RuntimeError):
    pass


class KnownRollback(RuntimeError):
    pass


class Unknown(RuntimeError):
    pass


class Pending(RuntimeError):
    pass


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def digest(value):
    return hashlib.sha256(encoded(value).encode()).hexdigest()


def decoded(value):
    return json.loads(value) if isinstance(value, str) else value


def operation_id(number=1):
    return f"{number:016x}" + uuid.uuid4().hex


def header_identity(h):
    return {
        k: h[k]
        for k in (
            "version",
            "account",
            "round",
            "day",
            "contract",
            "epoch",
            "deadline",
            "population",
            "count",
            "created",
        )
    }


def validate_receipt(receipt, number, kind, epoch, request=_HISTORICAL):
    if (receipt["round_no"], receipt["kind"], receipt["epoch"]) != (number, kind, epoch):
        raise Fenced("operation identity reused for different round/kind/epoch")
    if request is not _HISTORICAL and receipt["request_hash"] != digest(request):
        raise Fenced("operation identity reused for different request")


def task_identity(row):
    return {
        k: row[k]
        for k in (
            "id",
            "account_id",
            "kind",
            "context_id",
            "payload_json",
            "window_start",
            "window_end",
            "deadline_at",
        )
    }


class Rounds:
    def __init__(self, engine, epoch, *, now=None):
        self.engine, self.epoch, self.now = engine, epoch, now
        # Account transaction admission precedes borrowing a connection; source reads never hold it.
        self.admission = threading.RLock()
        self.stopped = threading.Event()

    @contextmanager
    def locked(self, authorized=True):
        with self.admission, store.transaction(self.engine) as c:
            guard = store._state(c, key=store.AZURE_GUARD, lock=True)
            if authorized:
                store._check_azure_epoch(guard, self.epoch)
                store._azure_enabled(guard)
            yield c, guard

    def key(self, number):
        if type(number) is not int or not 1 <= number < 2**63:
            raise ValueError("invalid round number")
        return PREFIX + azure.ACCOUNT_ID + ":" + str(number)

    def header(self, c, number, *, open_only=False, authorized=True):
        hot = getattr(c, "_round_hot", None)
        h = (
            hot["header"]
            if hot and hot["number"] == number
            else store._state(c, key=self.key(number), lock=True)
        )
        if not h:
            raise Expired("round missing: never recreate an allocated number")
        if (
            h.get("version") != 1
            or h.get("account") != azure.ACCOUNT_ID
            or h.get("round") != number
            or h.get("contract") != azure.CONTRACT
        ):
            raise Fenced("replaced or incompatible round header")
        if authorized and h["epoch"] != self.epoch:
            raise Fenced("historical round cannot authorize this epoch")
        if open_only and (
            h["state"] != "open"
            or (hot["clock"] if hot else store.database_now(c, self.now))
            >= policy.utc_naive(h["deadline"])
        ):
            raise Expired("round closed, collecting, or past original deadline")
        return h

    def write_header(self, c, h):
        data = encoded(h)
        if len(data.encode()) > 4096:
            raise ValueError("header exceeds 4KiB")
        changed = c.execute(
            text("UPDATE cost_job_state SET watermark_json=:j WHERE job_name=:k"),
            {"j": data, "k": self.key(h["round"])},
        )
        if changed.rowcount != 1:
            raise Fenced("header disappeared")

    def population(self, c, day, guard):
        # Full fixed population validation is only at create/resume/finish, not per source group.
        p = azure.validate_profile(guard["profile"], enabled=True)
        clock = store.database_now(c, self.now)
        azure.validate_day(day, now=clock, replay_days=p["replay_days"])
        if day < date.fromisoformat(guard["start_date"]):
            raise ValueError("day before configured start")
        start = policy.day_start(day)
        deadline = start + timedelta(days=p["replay_days"] + 1)
        rows = [
            dict(r)
            for r in c.execute(
                select(tasks)
                .where(tasks.c.account_id == azure.ACCOUNT_ID, tasks.c.window_start == start)
                .order_by(tasks.c.id)
                .limit(azure.MAX_CANDIDATES + 1)
            ).mappings()
        ]
        facts = [
            dict(r)
            for r in c.execute(
                select(machines)
                .where(machines.c.account_id == azure.ACCOUNT_ID, machines.c.usage_date == day)
                .limit(azure.MAX_CANDIDATES + 1)
            ).mappings()
        ]
        count = guard.get("days", {}).get(str(day), {}).get("candidates")
        if (
            type(count) is not int
            or not 1 <= count <= 5000
            or len(rows) != count
            or len(facts) != count
            or clock >= deadline
        ):
            raise ValueError("not a complete authorized planned population")
        by_machine = {r["machine_id"]: r for r in facts}
        for r in rows:
            q = r["payload_json"]
            f = by_machine.pop(q["machine_id"], None)
            if f is None:
                raise ValueError("member lacks unique billed fact")
            azure.validate_identity(f["region"], f["machine_id"], f["resource_class"])
            expected = {k: f[k] for k in ("region", "cluster_id", "machine_id", "resource_class")}
            expected.update(
                memory_supported=q.get("memory_supported"), contract_version=azure.CONTRACT
            )
            if (
                q != expected
                or type(q.get("memory_supported")) is not bool
                or f["cluster_id"] != ""
                or f["cpu_sample_minutes"] != f["memory_sample_minutes"]
                or not 0 <= f["cpu_sample_minutes"] <= 1440
                or r["id"]
                != store.identity(
                    "machine",
                    azure.ACCOUNT_ID,
                    f["region"],
                    "",
                    f["machine_id"],
                    str(day),
                    azure.CONTRACT,
                )
                or r["kind"] != "machine"
                or r["context_id"] is not None
                or r["deadline_at"] != deadline
                or r["window_end"] != start + timedelta(days=1)
                or r["status"] not in ("pending", "running", "retry", "done", "expired")
            ):
                raise ValueError("invalid immutable member identity/deadline")
            measured = {}
            for metric in policy.METRICS:
                avg, peak = f[metric + "_percent_sum"], f[metric + "_peak_percent"]
                if peak is None:
                    if avg != 0:
                        raise ValueError("missing pair has nonzero sentinel")
                elif policy.finite(avg) > policy.finite(peak) + 1e-9 or peak > 100:
                    raise ValueError("invalid stored pair")
                measured[metric] = peak is not None
            if r["status"] == "done" and not (
                measured["cpu"] and (not q["memory_supported"] or measured["memory"])
            ):
                raise ValueError("done without successful pairs")
            r["fact"] = f
        if by_machine:
            raise ValueError("unreferenced billed facts")
        return rows, deadline

    def create(self, day, number=None, op=None):
        request = None
        result = None
        try:
            with self.locked() as (c, guard):
                high = store._state(c, key=ALLOCATOR).get("high", 0)
                if type(high) is not int or high < 0:
                    raise Fenced("invalid account round high-water mark")
                number = high + 1 if number is None else number
                self.key(number)
                op = op or operation_id(number)
                self.number = number
                self.valid_op(op, number)
                rows, deadline = self.population(c, day, guard)
                population = digest([(r["id"], digest(task_identity(r))) for r in rows])
                binding = {
                    "version": 1,
                    "account": azure.ACCOUNT_ID,
                    "round": number,
                    "day": str(day),
                    "contract": azure.CONTRACT,
                    "epoch": self.epoch,
                    "deadline": str(deadline),
                    "population": population,
                    "count": len(rows),
                }
                request = binding
                existing = store._state(c, key=self.key(number), lock=True)
                if existing:
                    if any(existing.get(k) != v for k, v in binding.items()):
                        raise Fenced("duplicate create has different binding")
                    self.header(c, number, open_only=True)
                    self.validate_members(c, existing, rows)
                    return existing
                if number <= high:
                    raise Expired(
                        "allocated round number retired; header deletion is not permission to recreate"
                    )
                if number != high + 1:
                    raise ValueError("round number must be the next account sequence")
                inherited = [r for r in rows if r["status"] == "done"]
                initial_ops = {}
                h = dict(
                    binding,
                    state="open",
                    created=str(store.database_now(c, self.now)),
                    closed=None,
                    retain_until=None,
                    allocated=1 + (len(inherited) + 2) // 3,
                )
                c.execute(
                    text("INSERT INTO cost_job_state(job_name,watermark_json) VALUES (:k,:j)"),
                    {"k": self.key(number), "j": encoded(h)},
                )
                # Independent create-time qualification anchor, <=3 hashes per receipt; never a growing header list.
                for i in range(0, len(inherited), 3):
                    group, initial_op = inherited[i : i + 3], operation_id(number)
                    proof = {
                        r["id"]: {
                            "initial_status": "done",
                            "task_hash": digest(task_identity(r)),
                            "fact_hash": digest(r["fact"]),
                        }
                        for r in group
                    }
                    initial_ops.update({r["id"]: initial_op for r in group})
                    c.execute(
                        text(
                            "INSERT INTO azure_utilization_operation VALUES (:op,:n,'inherit',:hash,:epoch,'committed',:deadline,:result)"
                        ),
                        {
                            "op": initial_op,
                            "n": number,
                            "hash": digest(proof),
                            "epoch": self.epoch,
                            "deadline": deadline,
                            "result": encoded(proof),
                        },
                    )
                c.execute(
                    text(
                        "INSERT INTO azure_utilization_member(round_no,task_id,task_hash,header_hash,inherited_hash,initial_op) VALUES (:n,:id,:hash,:header,:done,:initial)"
                    ),
                    [
                        {
                            "n": number,
                            "id": r["id"],
                            "hash": digest(task_identity(r)),
                            "header": digest(header_identity(h)),
                            "done": digest(r["fact"]) if r["status"] == "done" else None,
                            "initial": initial_ops.get(r["id"]),
                        }
                        for r in rows
                    ],
                )
                if high:
                    c.execute(
                        text("UPDATE cost_job_state SET watermark_json=:j WHERE job_name=:k"),
                        {"k": ALLOCATOR, "j": encoded({"high": number})},
                    )
                else:
                    c.execute(
                        text("INSERT INTO cost_job_state(job_name,watermark_json) VALUES (:k,:j)"),
                        {"k": ALLOCATOR, "j": encoded({"high": number})},
                    )
                c.execute(
                    text(
                        "INSERT INTO azure_utilization_operation VALUES (:op,:n,'create',:hash,:epoch,'committed',:deadline,:result)"
                    ),
                    {
                        "op": op,
                        "n": number,
                        "hash": digest(binding),
                        "epoch": self.epoch,
                        "deadline": deadline,
                        "result": encoded(h),
                    },
                )
                store._azure_commit_check(c, deadline, self.now)
                result = h
            return result
        except Exception as error:
            if number is not None:
                error.round_id = number
                error.population_hash = request.get("population") if request else None
            if not store._azure_disconnect(error):
                raise
            return self.reconcile(number, op, "create", request=request)

    def validate_initial(self, c, h, member, task, fact=None, receipts=None):
        if not member["inherited_hash"] and not member["initial_op"]:
            return False
        if not member["inherited_hash"] or not member["initial_op"]:
            raise Fenced("inherited member lacks independent initial qualification")
        receipt = (
            receipts.get(member["initial_op"])
            if receipts is not None
            else c.execute(
                text("SELECT * FROM azure_utilization_operation WHERE operation_id=:op"),
                {"op": member["initial_op"]},
            )
            .mappings()
            .first()
        )
        data = decoded(receipt["result_json"]) if receipt else None
        proof = data.get(member["task_id"]) if isinstance(data, dict) else None
        if (
            not receipt
            or receipt["round_no"] != h["round"]
            or receipt["epoch"] != h["epoch"]
            or receipt["kind"] != "inherit"
            or receipt["state"] != "committed"
            or not isinstance(proof, dict)
            or proof.get("initial_status") != "done"
            or proof.get("task_hash") != member["task_hash"]
            or proof.get("fact_hash") != member["inherited_hash"]
            or task["status"] != "done"
        ):
            raise Fenced("not a qualified create-time done member")
        if fact is None:
            q = task["payload_json"]
            fact = (
                c.execute(
                    select(machines).where(
                        machines.c.account_id == azure.ACCOUNT_ID,
                        machines.c.usage_date == policy.usage_date(task["window_start"]),
                        machines.c.region == q["region"],
                        machines.c.cluster_id == q["cluster_id"],
                        machines.c.machine_id == q["machine_id"],
                    )
                )
                .mappings()
                .first()
            )
        if fact is None or digest(dict(fact)) != proof["fact_hash"]:
            raise Fenced("initial full fact including billing drifted")
        return True

    def validate_members(self, c, h, rows):
        members = list(
            c.execute(
                text("SELECT * FROM azure_utilization_member WHERE round_no=:n ORDER BY task_id"),
                {"n": h["round"]},
            ).mappings()
        )
        if (
            len(members) != h["count"]
            or digest([(m["task_id"], m["task_hash"]) for m in members]) != h["population"]
        ):
            raise Fenced("fixed member population/header changed")
        by_id = {r["id"]: r for r in rows}
        if set(by_id) != {m["task_id"] for m in members}:
            raise Fenced("day population drift")
        receipts = self.receipts(
            c, {m[k] for m in members for k in ("initial_op", "completed_op") if m[k]}
        )
        for m in members:
            r = by_id[m["task_id"]]
            if (
                m["header_hash"] != digest(header_identity(h))
                or m["task_hash"] != digest(task_identity(r))
                or (m["inherited_hash"] and m["inherited_hash"] != digest(r["fact"]))
            ):
                raise Fenced("member identity or inherited full fact drift")
            self.validate_initial(c, h, m, r, r["fact"], receipts)
            self.validate_completion(h, m, receipts)
        return members

    @staticmethod
    def validate_completion(h, member, receipts):
        if not member["completed_op"]:
            return False
        receipt = receipts.get(member["completed_op"])
        data = decoded(receipt["result_json"]) if receipt else None
        if (
            not receipt
            or receipt["round_no"] != h["round"]
            or receipt["epoch"] != h["epoch"]
            or receipt["state"] != "committed"
            or receipt["kind"] != "settle"
            or not isinstance(data, dict)
            or not isinstance(data.get(member["task_id"]), dict)
            or data[member["task_id"]].get("legal") is not True
        ):
            raise Fenced("completion pointer has no exact legal settlement")
        return True

    def resume(self, day, number):
        with self.locked() as (c, guard):
            h = self.header(c, number)
            if h["state"] not in ("open", "closed"):
                raise Expired("round is being collected")
            if h["day"] != str(day):
                raise Fenced("wrong day/round")
            rows, deadline = self.population(c, day, guard)
            if h["deadline"] != str(deadline):
                raise Fenced("original deadline changed")
            members = self.validate_members(c, h, rows)
            return h, [
                m["task_id"] for m in members if not m["inherited_hash"] and not m["completed_op"]
            ]

    def valid_op(self, op, number=None):
        if not isinstance(op, str) or re.fullmatch("[0-9a-f]{48}", op) is None:
            raise ValueError(
                "operation must contain round sequence plus 32 lowercase UUID hex characters"
            )
        if number is not None and int(op[:16], 16) != number:
            raise Fenced("operation belongs to a different round lifecycle")

    def reserve(self, c, h):
        allocated = h.get("allocated")
        if type(allocated) is not int or allocated < 1:
            raise Fenced("invalid operation allocation counter")
        if allocated >= 4 * h["count"] + 16:
            raise Pending("bounded operation capacity reached")
        changed = c.execute(
            text(
                "UPDATE cost_job_state SET watermark_json=JSON_SET(watermark_json,'$.allocated',:next) "
                "WHERE job_name=:key AND JSON_EXTRACT(watermark_json,'$.allocated')=:old"
            ),
            {"key": self.key(h["round"]), "old": allocated, "next": allocated + 1},
        )
        if changed.rowcount != 1:
            raise Fenced("operation allocation lost conditional update")
        h["allocated"] = allocated + 1

    def prepare(self, number, kind, request, op):
        """Explicit legacy reservation API only; normal claim/settle never call it."""
        self.valid_op(op, number)
        with self.locked() as (c, _):
            h = self.header(c, number, open_only=True)
            old = (
                c.execute(
                    text("SELECT * FROM azure_utilization_operation WHERE operation_id=:op"),
                    {"op": op},
                )
                .mappings()
                .first()
            )
            if old:
                validate_receipt(old, number, kind, self.epoch, request)
                if old["state"] == "committed":
                    return decoded(old["result_json"])
                raise Pending("prepared/aborted operation is never automatically replayed")
            self.reserve(c, h)
            c.execute(
                azure_operations.insert().values(
                    operation_id=op,
                    round_no=number,
                    kind=kind,
                    request_hash=digest(request),
                    epoch=self.epoch,
                    state="pending",
                    lease_until=store.database_now(c, self.now) + timedelta(minutes=5),
                )
            )
        return None

    def perform(self, number, kind, request, op, action):
        if self.stopped.is_set() and kind == "claim":
            raise Unknown("admission stopped; already-owned settlements may drain")
        self.valid_op(op, number)
        try:
            with self.locked() as (c, _):
                if c.dialect.name == "sqlite":
                    value = c.execute(
                        text("SELECT watermark_json FROM cost_job_state WHERE job_name=:k"),
                        {"k": self.key(number)},
                    ).scalar()
                    clock = store.database_now(c, self.now)
                else:
                    value, clock = c.execute(
                        text(
                            "SELECT watermark_json,UTC_TIMESTAMP(6) FROM cost_job_state WHERE job_name=:k"
                        ),
                        {"k": self.key(number)},
                    ).one_or_none() or (None, None)
                c._round_hot = {"number": number, "header": decoded(value) or {}, "clock": clock}
                h = self.header(c, number, open_only=True)
                old = self.receipts(c, [op]).get(op)
                if old:
                    validate_receipt(old, number, kind, self.epoch, request)
                    if old["state"] == "committed":
                        return decoded(old["result_json"])
                    if old["state"] == "pending":
                        raise Pending("explicit reservation requires recovery, never replay")
                    raise KnownRollback("durable cancellation fences this operation")
                self.reserve(c, h)
                result, expiry = action(c, h)
                c.execute(
                    text(
                        "INSERT INTO azure_utilization_operation VALUES (:op,:n,:kind,:hash,:epoch,'committed',:expiry,:j)"
                    ),
                    {
                        "op": op,
                        "n": number,
                        "kind": kind,
                        "hash": digest(request),
                        "epoch": self.epoch,
                        "expiry": expiry,
                        "j": encoded(result),
                    },
                )
                store._azure_commit_check(c, expiry, self.now)
            return result
        except Exception as error:
            if store._azure_disconnect(error):
                try:
                    return self.reconcile(number, op, kind, request=request)
                except (Unknown, Pending):
                    self.stopped.set()
                    raise
            raise

    def reconcile(self, number, op, kind, request=_HISTORICAL):
        self.valid_op(op, number)
        try:
            with self.admission:
                self.engine.dispose()
            with self.locked(authorized=False) as (c, _):
                # Lifecycle is checked before interpreting absence, even after header/receipts GC.
                h = self.header(c, number, authorized=False)
                if h["state"] == "gc":
                    raise Expired("round evidence being collected")
                receipt = (
                    c.execute(
                        text("SELECT * FROM azure_utilization_operation WHERE operation_id=:op"),
                        {"op": op},
                    )
                    .mappings()
                    .first()
                )
                if receipt:
                    validate_receipt(
                        receipt,
                        number,
                        kind,
                        h["epoch"] if request is _HISTORICAL else self.epoch,
                        request,
                    )
                    if receipt["state"] == "committed":
                        return decoded(receipt["result_json"])
                    if receipt["state"] == "pending" and policy.utc_naive(
                        receipt["lease_until"]
                    ) > store.database_now(c, self.now):
                        raise Pending("operation writer may still be active")
                    raise KnownRollback("serialized uncommitted intent; no automatic replay")
                if h["state"] != "open" or store.database_now(c, self.now) >= policy.utc_naive(
                    h["deadline"]
                ):
                    raise Expired("absence outside live round cannot prove rollback")
                # Absence alone is insufficient: this durable cancellation wins against any late/queued writer.
                self.reserve(c, h)
                c.execute(
                    azure_operations.insert().values(
                        operation_id=op,
                        round_no=number,
                        kind=kind,
                        request_hash=digest(request) if request is not _HISTORICAL else "0" * 64,
                        epoch=h["epoch"],
                        state="aborted",
                        lease_until=store.database_now(c, self.now),
                    )
                )
            raise KnownRollback(
                "cancellation committed under guard; no future writer of this exact operation may commit"
            )
        except (Expired, Fenced, KnownRollback, Pending):
            raise
        except Exception as error:
            self.stopped.set()
            raise Unknown("reconciliation DB unavailable; stop and drain") from error

    def receipts(self, c, refs):
        refs = sorted(set(refs))
        if not refs:
            return {}
        params = {f"p{i}": p for i, p in enumerate(refs)}
        sql = (
            "SELECT * FROM azure_utilization_operation WHERE operation_id IN ("
            + ",".join(":" + k for k in params)
            + ")"
        )
        return {r["operation_id"]: r for r in c.execute(text(sql), params).mappings()}

    def group(self, c, number, refs, h):
        refs = tuple(sorted(set(refs)))
        if not 1 <= len(refs) <= 3 or any(
            not isinstance(r, str) or re.fullmatch("[0-9a-f]{64}", r) is None for r in refs
        ):
            raise ValueError("requires 1..3 task references")
        params = {
            "n": number,
            "account": azure.ACCOUNT_ID,
            **{f"r{i}": r for i, r in enumerate(refs)},
        }
        names = tuple(tasks.c.keys())
        columns = ",".join("t." + k + " AS t__" + k for k in names)
        sql = (
            "SELECT m.*,"
            + columns
            + " FROM azure_utilization_member m JOIN utilization_task t ON t.id=m.task_id WHERE t.account_id=:account AND m.round_no=:n AND m.task_id IN ("
            + ",".join(f":r{i}" for i in range(len(refs)))
            + ") ORDER BY m.task_id"
        )
        rows = list(c.execute(text(sql), params).mappings())
        if len(rows) != len(refs) or any(
            m["header_hash"] != digest(header_identity(h)) or not m["t__id"] for m in rows
        ):
            raise Fenced("task not in fixed round or immutable header replaced")
        by_id = {m["task_id"]: {k: m["t__" + k] for k in names} for m in rows}
        for row in by_id.values():
            row["payload_json"] = decoded(row["payload_json"])
            for key in (
                "window_start",
                "window_end",
                "deadline_at",
                "due_at",
                "lease_until",
                "dispatched_at",
            ):
                if row[key] is not None:
                    row[key] = policy.utc_naive(row[key])
        return rows, by_id

    def facts(self, c, rows):
        keys = [store._azure_fact_key(r) for r in rows]
        if not keys:
            return {}
        query = select(machines).where(
            machines.c.account_id == azure.ACCOUNT_ID,
            tuple_(
                machines.c.usage_date,
                machines.c.region,
                machines.c.cluster_id,
                machines.c.machine_id,
            ).in_(keys),
        )
        return {
            (r["usage_date"], r["region"], r["cluster_id"], r["machine_id"]): dict(r)
            for r in c.execute(query).mappings()
        }

    def bulk(self, c, table, patches, predicate=None):
        if not patches:
            return
        fields = {k for p in patches.values() for k in p}
        values = {
            k: case(
                {ref: p[k] for ref, p in patches.items() if k in p},
                value=table.c.id,
                else_=table.c[k],
            )
            for k in fields
        }
        query = table.update().where(table.c.id.in_(patches))
        if predicate is not None:
            query = query.where(predicate)
        if c.execute(query.values(**values)).rowcount != len(patches):
            raise Fenced("conditional group DML rowcount mismatch; rollback whole group")

    def claim(self, number, refs, op=None):
        refs = sorted(set(refs))
        op = op or operation_id(number)

        def action(c, h):
            members, rows = self.group(c, number, refs, h)
            inherited_facts = self.facts(
                c, [rows[m["task_id"]] for m in members if m["inherited_hash"] or m["initial_op"]]
            )
            proofs = self.receipts(
                c, [m[key] for m in members for key in ("initial_op", "completed_op") if m[key]]
            )
            claimed, groups, patches = [], set(), {}
            clock = c._round_hot["clock"]
            for m in members:
                row = rows[m["task_id"]]
                if digest(task_identity(row)) != m["task_hash"]:
                    raise Fenced("claim identity drift")
                inherited = self.validate_initial(
                    c, h, m, row, inherited_facts.get(store._azure_fact_key(row)), proofs
                )
                completed = self.validate_completion(h, m, proofs)
                if inherited or completed:
                    continue
                if (
                    row["due_at"] > clock
                    or row["deadline_at"] <= clock
                    or not (
                        row["status"] in ("pending", "retry")
                        or row["status"] == "running"
                        and row["lease_until"] <= clock
                    )
                ):
                    continue
                patch = {
                    "status": "running",
                    "lease_token": self.epoch + uuid.uuid4().hex,
                    "lease_until": min(row["deadline_at"], clock + timedelta(minutes=5)),
                }
                patches[row["id"]] = patch
                claimed.append(dict(row, **patch))
                q = row["payload_json"]
                groups.add(
                    (row["window_start"], row["window_end"], q["region"], q["resource_class"])
                )
            if len(groups) > 1:
                raise ValueError("incompatible source group")
            predicate = and_(
                tasks.c.account_id == azure.ACCOUNT_ID,
                tasks.c.due_at <= clock,
                tasks.c.deadline_at > clock,
                or_(
                    tasks.c.status.in_(("pending", "retry")),
                    and_(tasks.c.status == "running", tasks.c.lease_until <= clock),
                ),
            )
            self.bulk(c, tasks, patches, predicate)
            if patches:
                params = {"op": op, "n": number, **{f"r{i}": ref for i, ref in enumerate(patches)}}
                changed = c.execute(
                    text(
                        "UPDATE azure_utilization_member SET owner_op=:op WHERE round_no=:n AND task_id IN ("
                        + ",".join(f":r{i}" for i in range(len(patches)))
                        + ")"
                    ),
                    params,
                )
                if changed.rowcount != len(patches):
                    raise Fenced("owner group rowcount mismatch")
            return claimed, min(
                (r["lease_until"] for r in claimed), default=policy.utc_naive(h["deadline"])
            )

        result = self.perform(number, "claim", refs, op, action)
        for row in result:
            for k in ("window_start", "window_end", "deadline_at", "due_at", "lease_until"):
                row[k] = policy.utc_naive(row[k])
        return result

    def settle(self, number, claims, daily, op=None, source_error=None):
        by_id = {r["id"]: r for r in claims}
        op = op or operation_id(number)
        request = {"claims": claims, "daily": daily, "error": source_error}

        def action(c, h):
            members, rows = self.group(c, number, by_id, h)
            fact_values = self.facts(c, rows.values())
            owners = self.receipts(c, [m["owner_op"] for m in members if m["owner_op"]])
            clock, results, expiries = c._round_hot["clock"], {}, []
            fact_patches, task_patches = {}, {}
            for m in members:
                row, claim = rows[m["task_id"]], by_id[m["task_id"]]
                owner = owners.get(m["owner_op"])
                if (
                    not owner
                    or owner["round_no"] != number
                    or owner["kind"] != "claim"
                    or owner["epoch"] != self.epoch
                    or owner["state"] != "committed"
                    or not any(
                        r["id"] == row["id"] and r["lease_token"] == claim["lease_token"]
                        for r in decoded(owner["result_json"])
                    )
                ):
                    raise Fenced("claim receipt belongs to a different round/owner")
                if (
                    m["completed_op"]
                    or m["inherited_hash"]
                    or row["status"] != "running"
                    or row["lease_token"] != claim["lease_token"]
                    or not row["lease_token"].startswith(self.epoch)
                    or digest(task_identity(row)) != m["task_hash"]
                    or task_identity(row) != task_identity(claim)
                    or clock >= min(row["lease_until"], row["deadline_at"])
                ):
                    raise Fenced("stale owner, identity drift, or completed member")
                values = daily.get(row["payload_json"]["machine_id"]) if daily is not None else None
                if source_error is None and values is None:
                    raise ValueError("legal source response must contain every claimed member")
                done = False
                if source_error is None:
                    old = fact_values.get(store._azure_fact_key(row))
                    if (
                        not old
                        or old["cluster_id"] != ""
                        or old["resource_class"] != row["payload_json"]["resource_class"]
                    ):
                        raise Fenced("missing or incompatible billed fact")
                    patch, ready = {}, []
                    for metric in policy.METRICS:
                        if metric == "memory" and not row["payload_json"]["memory_supported"]:
                            ready.append(True)
                            continue
                        avg, peak = (
                            values.get(metric + "_avg_percent"),
                            values.get(metric + "_peak_percent"),
                        )
                        if avg is not None or peak is not None:
                            avg, peak = policy.finite(avg), policy.finite(peak)
                            if avg > peak + 1e-9 or peak > 100:
                                raise ValueError("inconsistent Azure daily percentages")
                            if old[metric + "_peak_percent"] is None:
                                patch.update(
                                    {metric + "_percent_sum": avg, metric + "_peak_percent": peak}
                                )
                        ready.append(old[metric + "_peak_percent"] is not None or peak is not None)
                    if patch:
                        fact_patches[old["id"]] = patch
                    done = all(ready)
                task_patches[row["id"]] = (
                    {"status": "done", "lease_token": None, "lease_until": None}
                    if done
                    else store._retry_values(row, clock)
                )
                results[row["id"]] = {
                    "legal": source_error is None,
                    "outcome": "done" if done else "retry",
                    "values": values,
                    "error": source_error,
                    "token": claim["lease_token"],
                }
                expiries.append(min(row["lease_until"], row["deadline_at"]))
            self.bulk(c, machines, fact_patches)
            tokens = {ref: claim["lease_token"] for ref, claim in by_id.items()}
            self.bulk(
                c,
                tasks,
                task_patches,
                and_(
                    tasks.c.status == "running",
                    tasks.c.lease_token == case(tokens, value=tasks.c.id),
                    tasks.c.lease_until > clock,
                    tasks.c.deadline_at > clock,
                ),
            )
            params = {"op": op, "n": number, **{f"r{i}": ref for i, ref in enumerate(by_id)}}
            changed = c.execute(
                text(
                    (
                        "UPDATE azure_utilization_member SET completed_op=:op,owner_op=NULL"
                        if source_error is None
                        else "UPDATE azure_utilization_member SET owner_op=NULL"
                    )
                    + " WHERE round_no=:n AND completed_op IS NULL AND inherited_hash IS NULL AND task_id IN ("
                    + ",".join(f":r{i}" for i in range(len(by_id)))
                    + ")"
                ),
                params,
            )
            if changed.rowcount != len(by_id):
                raise Fenced("conditional member group DML failed")
            return results, min(expiries)

        return self.perform(number, "settle", request, op, action)

    def recover(self, number, limit=100):
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("recovery batch outside 1..100")
        with self.locked(authorized=False) as (c, _):
            self.header(c, number, authorized=False)
            rows = list(
                c.execute(
                    select(azure_operations.c.operation_id)
                    .where(
                        azure_operations.c.round_no == number,
                        azure_operations.c.state == "pending",
                        azure_operations.c.lease_until <= store.database_now(c, self.now),
                    )
                    .order_by(azure_operations.c.lease_until)
                    .limit(limit)
                ).scalars()
            )
            for op in rows:
                changed = c.execute(
                    text(
                        "UPDATE azure_utilization_operation SET state='aborted' WHERE operation_id=:op AND state='pending'"
                    ),
                    {"op": op},
                )
                if changed.rowcount != 1:
                    raise Fenced("pending recovery lost conditional update")
            return rows

    @staticmethod
    def validate_retention(seconds):
        if seconds is not None and (type(seconds) is not int or not 0 <= seconds <= 365 * 86400):
            raise ValueError(
                "retention must be explicit integer seconds within 0..31536000, or disabled"
            )

    def finish(self, day, number, retention_seconds=None, op=None):
        op = op or operation_id(number)
        self.valid_op(op, number)
        try:
            return self._finish(day, number, retention_seconds, op)
        except Exception as error:
            if not store._azure_disconnect(error):
                raise
            return self.reconcile(
                number, op, "close", request={"day": str(day), "retention": retention_seconds}
            )

    def _finish(self, day, number, retention_seconds, op):
        self.validate_retention(retention_seconds)
        with self.locked() as (c, guard):
            h = self.header(c, number)
            if h["day"] != str(day):
                raise Fenced("close called with wrong day")
            if h["state"] == "closed":
                return {
                    "round_complete": not h.get("abandoned", False),
                    "measurement_complete": h["measurement_complete"],
                }
            if h["state"] != "open":
                raise Fenced("wrong lifecycle/day")
            rows, _ = self.population(c, day, guard)
            members = self.validate_members(c, h, rows)
            pending = self.pending(c, number)
            active = any(
                r["status"] == "running" and r["lease_until"] > store.database_now(c, self.now)
                for r in rows
            )
            complete = (
                all(m["inherited_hash"] or m["completed_op"] for m in members)
                and not pending
                and not active
            )
            measurement = all(r["status"] == "done" for r in rows)
            if complete:
                clock = store.database_now(c, self.now)
                h.update(
                    state="closed",
                    closed=str(clock),
                    retain_until=(
                        str(clock + timedelta(seconds=retention_seconds))
                        if retention_seconds is not None
                        else None
                    ),
                    measurement_complete=measurement,
                )
                self.write_header(c, h)
                c.execute(
                    text(
                        "INSERT INTO azure_utilization_operation VALUES (:op,:n,'close',:hash,:epoch,'committed',:deadline,:result)"
                    ),
                    {
                        "op": op,
                        "n": number,
                        "hash": digest({"day": str(day), "retention": retention_seconds}),
                        "epoch": self.epoch,
                        "deadline": policy.utc_naive(h["deadline"]),
                        "result": encoded(
                            {"round_complete": True, "measurement_complete": measurement}
                        ),
                    },
                )
                store._azure_commit_check(c, policy.utc_naive(h["deadline"]), self.now)
            return {"round_complete": bool(complete), "measurement_complete": measurement}

    def retire(self, number, retention_seconds, op=None):
        """Close an expired incomplete round, explicitly NOT round-complete; never renew its deadline."""
        op = op or operation_id(number)
        self.valid_op(op, number)
        try:
            return self._retire(number, retention_seconds, op)
        except Exception as error:
            if not store._azure_disconnect(error):
                raise
            return self.reconcile(number, op, "retire", request={"retention": retention_seconds})

    def _retire(self, number, retention_seconds, op):
        self.validate_retention(retention_seconds)
        with self.locked(authorized=False) as (c, _):
            h = self.header(c, number, authorized=False)
            clock = store.database_now(c, self.now)
            if h["state"] != "open" or clock < policy.utc_naive(h["deadline"]):
                raise Pending("retire only expired open rounds")
            pending = self.pending(c, number)
            active = self.active_owners(c, number)
            if pending or active:
                raise Pending("resolve expired intents and drain active owners before retirement")
            h.update(
                state="closed",
                abandoned=True,
                closed=str(clock),
                retain_until=(
                    str(clock + timedelta(seconds=retention_seconds))
                    if retention_seconds is not None
                    else None
                ),
                measurement_complete=False,
            )
            self.write_header(c, h)
            result = {"round_complete": False, "abandoned": True}
            c.execute(
                text(
                    "INSERT INTO azure_utilization_operation VALUES (:op,:n,'retire',:hash,:epoch,'committed',:deadline,:result)"
                ),
                {
                    "op": op,
                    "n": number,
                    "hash": digest({"retention": retention_seconds}),
                    "epoch": h["epoch"],
                    "deadline": clock,
                    "result": encoded(result),
                },
            )
            return result

    def pending(self, c, number):
        return (
            c.execute(
                select(azure_operations.c.operation_id)
                .where(azure_operations.c.round_no == number, azure_operations.c.state == "pending")
                .limit(1)
            ).first()
            is not None
        )

    def active_owners(self, c, number):
        return (
            c.execute(
                select(tasks.c.id)
                .select_from(azure_members.join(tasks, tasks.c.id == azure_members.c.task_id))
                .where(
                    azure_members.c.round_no == number,
                    tasks.c.status == "running",
                    tasks.c.lease_until > store.database_now(c, self.now),
                )
                .limit(1)
            ).first()
            is not None
        )

    def gc(self, number, batch=100):
        if type(batch) is not int or not 1 <= batch <= 100:
            raise ValueError("GC batch outside 1..100")
        with self.locked(authorized=False) as (c, _):
            h = self.header(c, number, authorized=False)
            if (
                h["state"] not in ("closed", "gc")
                or h["retain_until"] is None
                or store.database_now(c, self.now) < policy.utc_naive(h["retain_until"])
            ):
                raise Pending("round open or retention not reached")
            pending = self.pending(c, number)
            active = self.active_owners(c, number)
            if pending or active:
                raise Pending("unresolved intent or active owner prevents GC")
            h["state"] = "gc"
            self.write_header(c, h)
            # Delete referencing members first; header='gc' rejects every resume/reconcile/write.
            refs = list(
                c.execute(
                    select(azure_members.c.task_id)
                    .where(azure_members.c.round_no == number)
                    .order_by(azure_members.c.task_id)
                    .limit(batch)
                ).scalars()
            )
            removed = (
                c.execute(
                    azure_members.delete().where(
                        azure_members.c.round_no == number, azure_members.c.task_id.in_(refs)
                    )
                ).rowcount
                if refs
                else 0
            )
            remaining = c.execute(
                text("SELECT COUNT(*) FROM azure_utilization_member WHERE round_no=:n"),
                {"n": number},
            ).scalar_one()
            if not remaining and removed < batch:
                ops = list(
                    c.execute(
                        select(azure_operations.c.operation_id)
                        .where(azure_operations.c.round_no == number)
                        .order_by(azure_operations.c.operation_id)
                        .limit(batch - removed)
                    ).scalars()
                )
                if ops:
                    removed += c.execute(
                        azure_operations.delete().where(
                            azure_operations.c.round_no == number,
                            azure_operations.c.operation_id.in_(ops),
                        )
                    ).rowcount
            receipts = c.execute(
                text("SELECT COUNT(*) FROM azure_utilization_operation WHERE round_no=:n"),
                {"n": number},
            ).scalar_one()
            if not remaining and not receipts:
                c.execute(
                    text("DELETE FROM cost_job_state WHERE job_name=:k"), {"k": self.key(number)}
                )
            return {"removed": removed, "finished": not remaining and not receipts}
