"""One bounded pass over an already planned Azure day; missing is not measurement completion."""
from __future__ import annotations

import json
import os
from collections import Counter
from datetime import date
from pathlib import Path

from sqlalchemy.exc import DBAPIError

from cost_insight.utilization import azure, azure_rounds, runner, store


class AzureDayIncomplete(RuntimeError):
    """Source failure, lost ownership or unsettled DB work must stop the sequential run."""


def persist_result(result):
    """Persist the bounded receipt consumed by the in-cluster coordinator."""
    encoded = json.dumps(result, default=str, sort_keys=True)
    target = os.environ.get("COST_INSIGHT_TERMINATION_LOG")
    if target:
        if len(encoded.encode()) > 4000:
            raise ValueError("Azure Job result exceeds termination receipt budget")
        Path(target).write_text(encoded, encoding="utf-8")
    return encoded


def publish_result(result):
    print(persist_result(result))


class _ObservedReader:
    def __init__(self, reader):
        self.reader = reader
        self.values = {}
        self.failed = False

    def daily(self, day, region, resource_class, machine_ids):
        try:
            values = self.reader.daily(day, region, resource_class, machine_ids)
            if not isinstance(values, dict) or set(values) != set(machine_ids):
                raise ValueError("incomplete source response identities")
            for machine_id, measurements in values.items():
                if not isinstance(measurements, dict):
                    raise TypeError("invalid source measurement object")
                self.values[(str(day), region, resource_class, machine_id)] = measurements
            return values
        except Exception:
            self.failed = True
            raise


def _receipt(reader, day, detail):
    return reader.values.get((str(day), detail["region"], detail["resource_class"], detail["machine_id"]))


def process_day(engine, day: date, *, reader=None, reader_factory=None, canary_task_ids=None,
                dry_run=False, now=None, expected_epoch=None, concurrency=1, round_id=None,
                retention_seconds=None, stop=None):
    """Create a new durable round, or explicitly resume the supplied round only.

    Missing/partial is a legal attempt, not measurement completion. Omitted
    retention disables evidence GC, rather than choosing a production policy.
    """
    if type(concurrency) is not int or concurrency not in (1, 4):
        raise ValueError("Azure concurrency must be 1 or 4")
    azure_rounds.Rounds.validate_retention(retention_seconds)
    if canary_task_ids is not None or dry_run:
        if round_id is not None or retention_seconds is not None or (canary_task_ids is not None and concurrency != 1):
            raise ValueError("canary/dry-run cannot create or resume durable rounds")
        return _process_canary(engine, day, reader=reader, canary_task_ids=canary_task_ids,
                               dry_run=dry_run, now=now, expected_epoch=expected_epoch)
    if reader is not None and (concurrency != 1 or reader_factory is not None):
        raise ValueError("concurrent slots require isolated reader factories, never a shared reader")
    initial = store.azure_day_progress(engine, day, now=now, expected_epoch=expected_epoch)
    state = store.load_azure_state(engine)
    if state["profile"]["credential"] != "workload_identity":
        raise ValueError("GKE Azure import requires explicit workload identity, never CLI fallback")
    epoch = initial["lease_epoch"]
    rounds = azure_rounds.Rounds(engine, epoch, now=now)
    header = rounds.create(day) if round_id is None else rounds.resume(day, round_id)[0]
    number = header["round"]
    try:
        execution = runner.work_azure_round(rounds, day, number,
            reader_factory or (lambda: reader if reader is not None else azure.AzureReader(state["profile"])),
            concurrency=concurrency, stop=stop)
        completion = (rounds.finish(day, number, retention_seconds) if not execution["stopped"]
                      else {"round_complete": False, "measurement_complete": False})
        final = store.azure_day_progress(engine, day, now=now, expected_epoch=epoch)
        if initial["task_ids"] != final["task_ids"]:
            raise AzureDayIncomplete("Azure population changed during the round")
        complete = completion["round_complete"] and not execution["stopped"]
        return {"account_id": azure.ACCOUNT_ID, "usage_day": str(day), "mode": "day",
                "candidates": initial["candidates"], "selected_tasks": initial["candidates"],
                "dry_run": False, "lease_epoch": epoch, "round_id": number,
                "population_hash": header["population"], "round_deadline": header["deadline"],
                "checkpoint_counts": final["checkpoint_counts"],
                "missing_tasks": final["checkpoint_counts"].get("retry", 0),
                "cpu_measured": final["cpu_measured"], "memory_measured": final["memory_measured"],
                "memory_supported": final["memory_supported"], "processing_complete": complete,
                "canary_complete": False, "measurement_complete": completion["measurement_complete"],
                "stopped": execution["stopped"],
                "basis": "durable round attempts and measured coverage are separate; missing remains N/A"}
    except Exception as exc:
        # Identity survives a failing CLI invocation without guessing the latest round.
        exc.round_id = number
        exc.population_hash = header["population"]
        if isinstance(exc, (runner.AzureSourceFailure, azure_rounds.Fenced, azure_rounds.Expired,
                            store.AzureCollectionDisabled)):
            failure = AzureDayIncomplete("Azure source failed or was fenced; round remains incomplete")
            failure.round_id, failure.population_hash = number, header["population"]
            raise failure from None
        raise


def _process_canary(engine, day: date, *, reader=None, canary_task_ids=None, dry_run=False, now=None,
                    expected_epoch=None):
    """Use the same public planner/task state, but do not repeatedly drain legitimate gaps.

    The old utilization-worker exit2 contract stays unchanged. Here a completed
    processing pass can leave missing supported pairs as durable retry/N/A; it
    cannot hide source exceptions, failed claims, expired tasks or unknown writes.
    """
    initial = store.azure_day_progress(engine, day, now=now, expected_epoch=expected_epoch)
    epoch = initial["lease_epoch"]
    ids = list(initial["task_ids"])
    mode = "canary" if canary_task_ids is not None else "day"
    if canary_task_ids is not None:
        if (not 1 <= len(canary_task_ids) <= 3 or len(set(canary_task_ids)) != len(canary_task_ids)
                or any(task_id not in ids for task_id in canary_task_ids)):
            raise ValueError("canary requires1..3 distinct checkpoints from the planned day")
        ids = list(canary_task_ids)
    summary = {"account_id": azure.ACCOUNT_ID, "usage_day": str(day), "mode": mode,
               "candidates": initial["candidates"], "selected_tasks": len(ids), "dry_run": dry_run,
               "lease_epoch": initial["lease_epoch"], "processing_complete": False}
    if dry_run:
        return {**summary, "checkpoint_counts": initial["checkpoint_counts"]}
    state = store.load_azure_state(engine)
    if state["profile"]["credential"] != "workload_identity":
        raise ValueError("GKE Azure import requires explicit workload identity, never CLI fallback")
    observed = _ObservedReader(reader or azure.AzureReader(state["profile"]))
    outcomes = Counter()
    pending_groups = {}
    for ref in ids:
        detail = initial["task_details"][ref]
        if detail["status"] != "done":
            pending_groups.setdefault((detail["region"], detail["resource_class"]), []).append(ref)
    # Nine is the largest multiple of the native group size (3) within the worker limit (10).
    for refs in pending_groups.values():
        for offset in range(0, len(refs), 9):
            try:
                outcomes.update(runner.work_batch(engine, None, refs[offset:offset + 9], now=now,
                                                  azure_reader=observed, azure_epoch=epoch))
            except runner.AzureSourceFailure:
                raise AzureDayIncomplete("permanent Azure source failure; stopping the day") from None
            if observed.failed:
                raise AzureDayIncomplete("Azure source attempt failed; not a legitimate missing-data result")
            if outcomes["fenced"]:
                raise AzureDayIncomplete("Azure source result was fenced")
    if mode == "canary":
        # Even an already/concurrently completed checkpoint needs a live source
        # observation; a saved fact alone cannot certify current source access.
        groups = {}
        for task_id in ids:
            detail = initial["task_details"][task_id]
            if _receipt(observed, day, detail) is None:
                groups.setdefault((detail["region"], detail["resource_class"]), []).append(detail["machine_id"])
        for (region, resource_class), machine_ids in groups.items():
            try:
                observed.daily(day, region, resource_class, machine_ids)
            except DBAPIError:
                raise
            except Exception:  # noqa: BLE001 -- stop on source failure without exposing response/token data.
                raise AzureDayIncomplete("live Azure canary source verification failed") from None
    final = store.azure_day_progress(engine, day, now=now, expected_epoch=epoch)
    if final["lease_epoch"] != initial["lease_epoch"] or final["task_ids"] != initial["task_ids"]:
        raise AzureDayIncomplete("Azure ownership or candidate population changed during processing")
    missing = 0
    for task_id in ids:
        status = final["task_states"][task_id]
        detail = final["task_details"][task_id]
        measured = _receipt(observed, day, detail)
        if status == "done":
            continue
        if status == "retry" and measured is not None and (
            measured.get("cpu_peak_percent") is None
            or (detail["memory_supported"] and measured.get("memory_peak_percent") is None)
        ):
            missing += 1
            continue
        raise AzureDayIncomplete("Azure day has unattempted, expired or unsettled checkpoints")
    result = {**summary, "checkpoint_counts": final["checkpoint_counts"], "missing_tasks": missing,
              "cpu_measured": final["cpu_measured"], "memory_measured": final["memory_measured"],
              "memory_supported": final["memory_supported"],
              "processing_complete": mode == "day", "canary_complete": mode == "canary",
              "measurement_complete": final["checkpoint_counts"].get("done", 0) == final["candidates"],
              "basis": "processing completeness and measured coverage are separate; missing remains N/A"}
    if mode == "canary":
        samples = []
        for task_id in ids:
            detail = final["task_details"][task_id]
            measured = _receipt(observed, day, detail)
            values = {key: detail[key] for key in ("cpu_avg_percent", "cpu_peak_percent", "memory_avg_percent", "memory_peak_percent")}
            if any(value is None for value in values.values()):
                raise AzureDayIncomplete("canary requires complete measured pairs, not N/A")
            if measured is None or any(measured.get(key) is None or abs(measured[key] - value) > 1e-9
                                       for key, value in values.items()):
                raise AzureDayIncomplete("canary stored values differ from the measured source values")
            samples.append({"region": detail["region"], "machine_id": detail["machine_id"],
                            "resource_class": detail["resource_class"], **values})
        result["stored_samples"] = samples
    return result
