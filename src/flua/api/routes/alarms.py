"""Alarm partitions (hc3-rest-api misc.md, alarms section).

The HC3 partition model, natively: state-owned partitions (seeded or
POST-created — the same kind; nothing is auto-created) with a devices
list, breach
derived from listed sensors (binarySensor types with value=true), live
com.fibaro.alarmPartition QAs as partitions (armed/breached mirror the QA's
own properties; arm/disarm dispatches the QA's actions), and the
AlarmPartition*/Home* event set in the refreshStates feed. Reads merge with
the real HC3's partitions online (sim wins on id clashes); writes stay in
the emulator (the house-entity model).

This supersedes the bundled alarmEndpoint.lua sim device, which stays
available for compatibility for now.
"""

from __future__ import annotations

import time
from typing import Any

from ... import messages
from ..request import ApiRequest, remote_get
from ..state import SimState, public


def _now(req: ApiRequest) -> float:
    return req.clock.time if req.clock is not None else time.time()


def _find(state: SimState, partition_id: Any) -> tuple[dict[str, Any] | None, bool]:
    """(partition, is_qa) for a state-owned or QA partition."""
    try:
        partition_id = int(partition_id)
    except (TypeError, ValueError):
        return None, False
    owned = state.partition(partition_id)
    if owned is not None:
        return owned, False
    qa = state.qa_partition(partition_id)
    return qa, qa is not None


def _arm_owned(state: SimState, req: ApiRequest, partition: dict[str, Any]) -> None:
    was_armed = state.house_armed()
    partition["armed"] = True
    partition["lastActionAt"] = int(_now(req))
    state.record_alarm_event(
        "AlarmPartitionArmedEvent",
        {"partitionId": int(partition["id"]), "armed": True},
        _now(req),
    )
    state.record_home_state_change(was_armed, state.house_armed(), _now(req))
    # arming while a listed sensor is already breached kicks the alarm off
    # immediately
    state.recompute_partition_breach(int(partition["id"]), _now(req))


def _disarm_owned(state: SimState, req: ApiRequest, partition: dict[str, Any]) -> None:
    was_armed = state.house_armed()
    partition["armed"] = False
    partition["lastActionAt"] = int(_now(req))
    state.record_alarm_event(
        "AlarmPartitionArmedEvent",
        {"partitionId": int(partition["id"]), "armed": False},
        _now(req),
    )
    state.record_home_state_change(was_armed, state.house_armed(), _now(req))


def _dispatch_qa(req: ApiRequest, qa_id: int, action: str) -> None:
    if req.emit is not None:
        req.emit(messages.device_action(qa_id, action, []))


def partitions_list(state: SimState, req: ApiRequest) -> tuple[Any, int]:
    local = state.all_partitions()
    remote = remote_get(req, "/alarms/v1/partitions")
    if remote is not None:
        remote_list, _ = remote
        if isinstance(remote_list, list):
            merged = {int(p["id"]): p for p in remote_list}
            merged.update({int(p["id"]): p for p in local})  # sim wins on clashes
            local = [merged[i] for i in sorted(merged)]
    return public(local), 200


def partitions_breached(state: SimState, req: ApiRequest) -> tuple[Any, int]:
    # the real HC3 returns the breached partition IDS (array<integer>)
    ids = sorted(p["id"] for p in state.all_partitions() if p.get("breached"))
    remote = remote_get(req, "/alarms/v1/partitions/breached")
    if remote is not None:
        remote_ids, _ = remote
        if isinstance(remote_ids, list):
            ids = sorted(set(ids) | {int(i) for i in remote_ids if isinstance(i, int)})
    return public(ids), 200


def partition_get(state: SimState, req: ApiRequest) -> tuple[Any, int]:
    partition, _ = _find(state, req.path_params["id"])
    if partition is not None:
        return public(partition), 200
    remote = remote_get(req, "/alarms/v1/partitions/" + str(req.path_params["id"]))
    if remote is not None:
        data, status = remote
        return public(data), status
    return None, 404


def partition_create(state: SimState, req: ApiRequest) -> tuple[Any, int]:
    body = req.body if isinstance(req.body, dict) else {}
    name = body.get("name")
    if not name:
        return None, 400  # NewPartitionDto requires a name
    devices = body.get("devices")
    if devices is not None and not isinstance(devices, list):
        return None, 400  # the DTO's devices is an array of ids
    try:
        device_ids = [int(d) for d in (devices or [])]
    except (TypeError, ValueError):
        return None, 400
    partition_id = state.next_partition_id()
    state.alarms[partition_id] = {
        "id": partition_id,
        "name": str(name),
        "armed": False,
        "breached": False,
        "armDelay": int(body.get("armDelay") or 0),
        "breachDelay": int(body.get("breachDelay") or 0),
        "devices": device_ids,
    }
    state.record_alarm_event(
        "AlarmPartitionModifiedEvent", {"partitionId": partition_id}, _now(req)
    )
    # a partition created around an already-open sensor shows breached
    # right away (same rule as arming)
    state.recompute_partition_breach(partition_id, _now(req))
    return {"id": partition_id}, 201


def partition_update(state: SimState, req: ApiRequest) -> tuple[Any, int]:
    partition = state.partition(req.path_params["id"])
    if partition is None:
        return None, 404
    body = req.body if isinstance(req.body, dict) else {}
    if "name" in body:
        partition["name"] = str(body["name"])
    for key in ("armDelay", "breachDelay"):
        if key in body:
            partition[key] = int(body[key] or 0)
    if "devices" in body:
        devices = body["devices"]
        if not isinstance(devices, list):
            return None, 400  # the DTO's devices is an array of ids
        try:
            partition["devices"] = [int(d) for d in devices]
        except (TypeError, ValueError):
            return None, 400
        state.recompute_partition_breach(int(partition["id"]), _now(req))
    state.record_alarm_event(
        "AlarmPartitionModifiedEvent", {"partitionId": int(partition["id"])}, _now(req)
    )
    return None, 204


def partition_delete(state: SimState, req: ApiRequest) -> tuple[Any, int]:
    partition_id = req.path_params["id"]
    if state.partition(partition_id) is None:
        return None, 404  # QA partitions own themselves
    del state.alarms[int(partition_id)]
    state.record_alarm_event(
        "AlarmPartitionModifiedEvent", {"partitionId": int(partition_id)}, _now(req)
    )
    return None, 204


def partition_arm(state: SimState, req: ApiRequest) -> tuple[Any, int]:
    partition, is_qa = _find(state, req.path_params["id"])
    if partition is None:
        return None, 404
    if is_qa:
        _dispatch_qa(req, int(partition["id"]), "arm")
    else:
        _arm_owned(state, req, partition)
    return None, 202


def partition_disarm(state: SimState, req: ApiRequest) -> tuple[Any, int]:
    partition, is_qa = _find(state, req.path_params["id"])
    if partition is None:
        return None, 404
    if is_qa:
        _dispatch_qa(req, int(partition["id"]), "disarm")
    else:
        _disarm_owned(state, req, partition)
    return None, 202


def partitions_arm_all(state: SimState, req: ApiRequest) -> tuple[Any, int]:
    for partition in state.all_partitions():
        if state.qa_partition(partition["id"]) is not None:
            _dispatch_qa(req, int(partition["id"]), "arm")
        else:
            _arm_owned(state, req, partition)
    return None, 202


def partitions_disarm_all(state: SimState, req: ApiRequest) -> tuple[Any, int]:
    for partition in state.all_partitions():
        if state.qa_partition(partition["id"]) is not None:
            _dispatch_qa(req, int(partition["id"]), "disarm")
        else:
            _disarm_owned(state, req, partition)
    return None, 202


def _try_result(
    state: SimState, req: ApiRequest, partition: dict[str, Any], is_qa: bool
) -> dict[str, Any]:
    if is_qa:
        # the QA owns its sensor logic: dispatch its arm and report accepted
        _dispatch_qa(req, int(partition["id"]), "arm")
        return {"id": int(partition["id"]), "result": "armed"}
    breached = state.breached_device_ids(partition)
    if breached:
        # the real HC3 arms after the delay once the sensors clear — the sim
        # reports the blockers and leaves the arming to the caller (the
        # check-before-arm use case)
        return {
            "id": int(partition["id"]),
            "result": "armDelayed",
            "armTime": int(_now(req)) + int(partition.get("armDelay") or 0),
            "breachedDevices": breached,
        }
    _arm_owned(state, req, partition)
    return {"id": int(partition["id"]), "result": "armed"}


def partition_try_arm(state: SimState, req: ApiRequest) -> tuple[Any, int]:
    partition, is_qa = _find(state, req.path_params["id"])
    if partition is None:
        return None, 404
    return public(_try_result(state, req, partition, is_qa)), 200


def partitions_try_arm(state: SimState, req: ApiRequest) -> tuple[Any, int]:
    out = []
    for partition in state.all_partitions():
        is_qa = state.qa_partition(partition["id"]) is not None
        out.append(_try_result(state, req, partition, is_qa))
    return public(out), 200
