"""Local protocol-1 schedules using the aioswitcher session and packet templates.

LAN and cloud lists are independent. No operation here can replay a write or
translate a timer ID between transports.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import Any

from aioswitcher.schedule import Days
from aioswitcher.schedule.tools import time_to_hexadecimal_timestamp
from homeassistant.exceptions import HomeAssistantError

from . import lan, lan_api
from .api import SwitcherApiError
from .devices import Family, is_water_heater
from .schedules import _encode, _invalid, _parse, _Timer, _updated

_READ_ERRORS = (*lan._LAN_ERRORS, SwitcherApiError)


def _decode(response) -> dict[int, _Timer]:
    """Keep enabled flags and absolute timestamps lost in the library's display model.

    NVDeviceAnalyzeManager.S201DataParser0x0201 reads the same nested list as
    the cloud parser at byte 40. aioswitcher.schedule.parser reads the rows
    at byte 45. Verify both views, including IDs, before exposing an entry.
    """
    frame = lan_api._frame(response, 45)
    timers = _parse(Family.PLUG, frame[40:-4])
    decoded = {timer.timer_id: timer for timer in timers}
    if {slot.schedule_id for slot in response.schedules} != {str(tid) for tid in decoded}:
        raise ValueError("Inconsistent local schedule IDs")
    return decoded


def _clock_args(timer: _Timer) -> tuple[str, str, set[Days]] | None:
    """Only accept a lossless conversion to aioswitcher's host-local HH:MM API."""
    if not timer.enabled or not timer.end or timer.value != 1:
        return None
    clocks = []
    for stamp in (timer.start, timer.end):
        clock = time.strftime("%H:%M", time.localtime(stamp))
        encoded = bytes.fromhex(time_to_hexadecimal_timestamp(clock))
        if int.from_bytes(encoded, "little") != stamp:
            # This includes other dates and ambiguous or skipped clock times.
            return None
        clocks.append(clock)
    return clocks[0], clocks[1], {day for day in Days if day.bit_rep & timer.period}


def _confirmed(
    before: dict[int, _Timer], after: dict[int, _Timer], deleted: int | None, added: _Timer | None
) -> bool:
    """A fresh list must show only the requested change, including disabled slots."""
    if deleted is not None:
        return after == {tid: timer for tid, timer in before.items() if tid != deleted}
    if added is not None and added.timer_id in before:
        # Updates must preserve the original slot ID, including ID zero.
        return after == {**before, added.timer_id: added}
    new_ids = after.keys() - before.keys()
    if len(new_ids) != 1 or added is None:
        return False
    new_id = next(iter(new_ids))
    return 0 <= new_id <= 9 and after == {**before, new_id: replace(added, timer_id=new_id)}


async def _read(st: dict, cfg: dict, check: Callable[[], None]) -> dict[int, _Timer]:
    async with asyncio.timeout(lan.READ_TIMEOUT), lan._connection(st, cfg) as api:
        check()
        response = await api.get_schedules()
    check()
    return _decode(response)


def _result(timers: dict[int, _Timer]) -> dict:
    return {"transport": "local", "schedules": [timer.public() for timer in timers.values()]}


async def manage(router: lan.LanRouter, key: str, row: dict, data: Mapping[str, Any]) -> dict:
    """Run one authorized list or read-modify-verify sequence, with no fallback."""
    st = dict(row)
    action = data["action"]
    model = lan_api.model_for(st)
    if (
        data.get("transport") != "local"
        or data["did"] != st["did_int"]
        or key != str(st["did_int"])
        or data.get("line_no", 0) != 0
        or model is None
        or model.protocol_type != 1
        or st["family"] != Family.PLUG
        or action not in ("list", "create", "update", "delete")
    ):
        raise _invalid("schedule_local")
    if action != "list" and data.get("confirm") is not True:
        raise _invalid("schedule_confirm")
    boiler = is_water_heater(st["device_type"])
    if st.get("boiler") is not boiler or (not boiler and st["device_type"].upper() != "01A8"):
        raise _invalid("schedule_local")
    binding = router.bindings.get(key)
    if not binding or not lan._bound(st, binding):
        raise _invalid("schedule_local")
    cfg = dict(binding)

    def check() -> None:
        if not router._active(key, st, cfg) or not lan._same(st, router.co.require_device(key)):
            raise lan._error()

    async with router._lock(st):
        check()
        await router._check_guest(key, st)
        check()
        expected = None
        tid = data.get("timer_id")
        delete_id = tid if action == "delete" else None
        try:
            before = await _read(st, cfg, check)
        except _READ_ERRORS:
            raise lan._error() from None
        if action == "list":
            return _result(before)
        if action != "create":
            if tid not in before or (
                "_reviewed" in data and before[tid].public() != data["_reviewed"]
            ):
                raise _invalid("stale")
            if type(tid) is not int or not 0 <= tid <= 9:
                raise _invalid("schedule_local")
        elif len(before) >= 8:
            raise _invalid("schedule_full")

        if action != "delete":
            old = before.get(tid)
            if old and (old.value not in (0, 1) or (boiler and old.value != 1)
                        or (not boiler and old.end)):
                raise _invalid("schedule_local")
            # Validate against the actual current shutoff limit after the list read.
            try:
                current = await lan._observe(st, cfg)
            except _READ_ERRORS:
                raise lan._error() from None
            check()
            limit = current.get("auto_shutdown_s")
            if boiler and (type(limit) is not int or limit <= 0):
                raise lan._error()
            expected = _updated({**st, "auto_shutdown_s": limit}, data, old)
            if action == "create":
                expected = replace(expected, timer_id=255)
            if (
                expected == old or 255 in before
                or any(replace(timer, timer_id=expected.timer_id) == expected
                       for i, timer in before.items() if i != tid)
            ):
                raise _invalid()

        await router._check_guest(key, st)
        check()
        # Another client can change or reuse a slot during the shutoff and
        # account checks. Re-read the entire list before committing the change.
        try:
            current_slots = await _read(st, cfg, check)
        except _READ_ERRORS:
            raise lan._error() from None
        if current_slots != before:
            raise _invalid("stale")
        sent = False
        try:
            async with asyncio.timeout(lan.WRITE_TIMEOUT), lan._connection(st, cfg) as api:
                check()
                if expected is not None:
                    def check_timer() -> None:
                        check()
                        if (expected.enabled and (not expected.period or "start" in data)
                                and expected.start <= time.time() + lan.WRITE_TIMEOUT):
                            raise _invalid()

                    check_timer()
                    # Keep the public HH:MM method only for a lossless conversion.
                    args = _clock_args(expected) if action == "create" else None
                    sent = True
                    if args is not None:
                        response = await api.create_schedule(*args)
                    else:
                        response = await lan_api.s201_extra(
                            api, cfg["device_id"], check_timer,
                            timer=_encode(Family.PLUG, expected), update=action == "update",
                        )
                else:
                    sent = True
                    response = await api.delete_schedule(str(delete_id))
                if getattr(response, "successful", False) is not True:
                    raise RuntimeError("Missing schedule acknowledgement")
        except _READ_ERRORS:
            raise lan._error("lan_uncertain" if sent else "lan_failed") from None

        for delay in lan.VERIFY_DELAYS:
            await asyncio.sleep(delay)
            try:
                check()
                after = await _read(st, cfg, check)
            except HomeAssistantError:
                break
            except _READ_ERRORS:
                continue
            if _confirmed(before, after, delete_id, expected):
                return {"verified": True, **_result(after)}
        raise lan._error("lan_uncertain")
