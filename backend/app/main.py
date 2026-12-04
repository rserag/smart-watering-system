import asyncio
import hmac
import logging
from contextlib import suppress
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any
from uuid import uuid4

from fastapi import Depends, FastAPI, HTTPException, Path, Query, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import ValidationError
from sqlalchemy import inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.middleware.sessions import SessionMiddleware

from app.auth import lookup_user_session, require_user, router as auth_router
from app.config import get_settings
from app.database import SessionLocal, engine, get_session
from app.diagnostics import (router as diagnostics_router, controller_states, is_operator, require_operator,
    redact, store_state, guard_conflicting_write, record_snapshot, record_action, purge_diagnostics)
from app.diagnostics_protocol import DebugSnapshot, DebugAction
from app.device_configuration import ConfigurationSnapshot, active_thresholds, save_configuration_query
from app.history_export import history_csv
from app.hubs import dashboard_hub, device_hub
from app.pulse_settings import ConfigurationAck, PulseRequest, configure_pulse
from app.models import (
    Base,
    Command,
    Device,
    DeviceConfiguration,
    MainTankState,
    TelemetrySample,
    TelegramDelivery,
    UserSession,
    WateringEvent,
    SoilProbeSample,
    ZoneSample,
    ZoneSettings,
)
from app.zone_settings import ZoneNameRequest, legacy_zone_names_query, save_zone_name_query
from app.telegram_settings import HourlySilentRequest, configure_hourly_silent, supports_hourly_silent
from app.recovery import (
    RECOVERY_COMMANDS,
    UNSAFE_QUEUED_RECOVERY_COMMANDS,
    RecoveryRequest,
    recover_zone,
    supports_paused_recovery,
)
from app.protocol import (
    CommandAck,
    CommandRequest,
    DeviceHello,
    TelegramDeliveryMessage,
    TelemetryMessage,
)


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger("watering-server")
settings = get_settings()


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


@asynccontextmanager
async def lifespan(_: FastAPI):
    async with engine.begin() as connection:
        needs_legacy_names = not await connection.run_sync(lambda sync: inspect(sync).has_table("zone_settings"))
        await connection.run_sync(Base.metadata.create_all)
        if needs_legacy_names:
            await connection.execute(legacy_zone_names_query())
    async def retention_worker():
        while True:
            try:
                async with SessionLocal() as session:
                    await purge_diagnostics(session)
            except Exception:
                logger.exception("diagnostic retention cleanup failed")
            await asyncio.sleep(3600)
    retention = asyncio.create_task(retention_worker())
    yield
    retention.cancel()
    with suppress(asyncio.CancelledError):
        await retention
    await engine.dispose()


app = FastAPI(title="Watering System Server", version="0.4.0", lifespan=lifespan)
app.add_middleware(
    SessionMiddleware,
    secret_key=settings.session_secret,
    same_site="lax",
    https_only=True,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH"],
    allow_headers=["Content-Type"],
)
app.include_router(auth_router)
app.include_router(diagnostics_router)


@app.get("/health")
async def health(session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    await session.execute(text("SELECT 1"))
    return {
        "status": "ok",
        "database": "ok",
        "connectedDevices": await device_hub.connected_ids(),
        "authMode": settings.auth_mode,
        "serverConfigVersion": settings.server_config_version,
        "telegramDelivery": "device-direct",
    }


def latest_telemetry_query(device_id: str):
    return (
        select(TelemetrySample)
        .where(TelemetrySample.device_id == device_id)
        # The database clock can jump; the generated ID remains the authoritative
        # insertion order for deciding which controller state is current.
        .order_by(TelemetrySample.id.desc())
        .limit(1)
    )


async def latest_snapshot(session: AsyncSession, device: Device) -> dict[str, Any]:
    latest_result = await session.execute(latest_telemetry_query(device.id))
    latest = latest_result.scalar_one_or_none()
    names_result = await session.execute(select(ZoneSettings).where(ZoneSettings.device_id == device.id))
    zone_names = {item.zone_id: item.name for item in names_result.scalars()}
    configuration = await session.get(DeviceConfiguration, device.id)
    thresholds = active_thresholds(configuration, device.config_revision)
    zones: list[dict[str, Any]] = []
    wifi_rssi: int | None = None
    telegram_status: dict[str, Any] = {
        "directTelegram": False,
        "telegramDebugEnabled": False,
        "telegramHourlySilent": False,
        "telegramConfigured": False,
        "telegramPendingMessages": 0,
        "telegramLastSendSucceeded": False,
        "telegramWorkerRunning": False,
        "telegramTimeReady": False,
        "telegramLastFailureStage": None,
    }
    if latest is not None:
        recovery_states = {zone["id"]: zone for zone in latest.payload.get("zones", [])}
        wifi_rssi = latest.wifi_rssi
        telegram_status = {
            "directTelegram": bool(latest.payload.get("directTelegram", False)),
            "telegramDebugEnabled": bool(latest.payload.get("telegramDebugEnabled", False)),
            "telegramHourlySilent": bool(latest.payload.get("telegramHourlySilent", False)),
            "telegramConfigured": bool(latest.payload.get("telegramConfigured", False)),
            "telegramPendingMessages": int(latest.payload.get("telegramPendingMessages", 0)),
            "telegramLastSendSucceeded": bool(latest.payload.get("telegramLastSendSucceeded", False)),
            "telegramWorkerRunning": bool(latest.payload.get("telegramWorkerRunning", False)),
            "telegramTimeReady": bool(latest.payload.get("telegramTimeReady", False)),
            "telegramLastFailureStage": latest.payload.get("telegramLastFailureStage"),
        }
        zone_result = await session.execute(
            select(ZoneSample).where(ZoneSample.telemetry_id == latest.id).order_by(ZoneSample.zone_id)
        )
        for zone in zone_result.scalars():
            event_result = await session.execute(
                select(WateringEvent)
                .where(WateringEvent.device_id == device.id, WateringEvent.zone_id == zone.zone_id)
                .order_by(WateringEvent.id.desc())
                .limit(1)
            )
            event = event_result.scalar_one_or_none()
            zones.append(
                {
                    "id": zone.zone_id,
                    "name": zone_names.get(zone.zone_id),
                    "thresholds": thresholds.get(zone.zone_id),
                    "raw": zone.raw,
                    "filteredRaw": zone.filtered_raw,
                    "moisturePercent": zone.moisture_percent,
                    "sensorValid": zone.sensor_valid,
                    "phase": zone.phase,
                    "relayOn": zone.relay_on,
                    "wateringOnMsThisCycle": zone.watering_on_ms_this_cycle,
                    "fault": zone.fault,
                    "paused": recovery_states.get(zone.zone_id, {}).get("paused", False),
                    "recoveryGeneration": recovery_states.get(zone.zone_id, {}).get("recoveryGeneration", 0),
                    "lastWateredAt": event.started_at.isoformat() if event else None,
                }
            )
    tank_state = await session.get(MainTankState, device.id)
    connected = device.id in await device_hub.connected_ids()
    return {
        "id": device.id,
        "online": connected,
        "firmwareVersion": device.firmware_version,
        "bootId": device.boot_id,
        "schemaVersion": device.schema_version,
        "configRevision": device.config_revision,
        "automaticWateringEnabled": device.automatic_watering_enabled,
        "diagnosticsVersion": controller_states.get(device.id, {}).get("version"),
        "debug": redact(controller_states.get(device.id, {}).get("state", {}), False),
        "lastSeenAt": device.last_seen_at.isoformat(),
        "telemetryReceivedAt": latest.received_at.isoformat() if latest is not None else None,
        "telemetryBootId": latest.boot_id if latest is not None else None,
        "telemetryId": latest.id if latest is not None else None,
        "wifiRssi": wifi_rssi,
        "mainTankLow": tank_state.is_low if tank_state is not None else None,
        "mainTankLastChangedAt": tank_state.last_changed_at.isoformat() if tank_state is not None else None,
        **telegram_status,
        "zones": zones,
        "soilProbe": latest.payload.get("soilProbe") if latest is not None else None,
    }


async def all_snapshots(session: AsyncSession) -> list[dict[str, Any]]:
    result = await session.execute(select(Device).order_by(Device.id))
    return [await latest_snapshot(session, device) for device in result.scalars()]


@app.get("/api/devices")
async def list_devices(
    _: Annotated[UserSession, Depends(require_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> list[dict[str, Any]]:
    return await all_snapshots(session)


@app.get("/api/devices/{device_id}/latest")
async def get_latest(
    device_id: str,
    _: Annotated[UserSession, Depends(require_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> dict[str, Any]:
    device = await session.get(Device, device_id)
    if device is None:
        raise HTTPException(status_code=404, detail="Unknown device")
    return await latest_snapshot(session, device)


@app.patch("/api/devices/{device_id}/zones/{zone_id}")
async def update_zone_name(
    device_id: str,
    zone_id: Annotated[int, Path(ge=1, le=16)],
    request: ZoneNameRequest,
    _: Annotated[UserSession, Depends(require_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> dict[str, Any]:
    if await session.get(Device, device_id) is None:
        raise HTTPException(status_code=404, detail="Unknown device")
    known_zone = await session.scalar(
        select(ZoneSample.id).where(
            ZoneSample.device_id == device_id, ZoneSample.zone_id == zone_id,
        ).limit(1)
    )
    if known_zone is None:
        raise HTTPException(status_code=404, detail="Unknown zone")
    name = request.name or None
    await session.execute(save_zone_name_query(device_id, zone_id, name))
    await session.commit()
    zone = {"id": zone_id, "name": name}
    await dashboard_hub.broadcast({"type": "zone.updated", "deviceId": device_id, "zone": zone})
    return zone


@app.get("/api/devices/{device_id}/zones/{zone_id}/pulse")
async def get_zone_pulse(
    device_id: str,
    zone_id: Annotated[int, Path(ge=1, le=5)],
    _: Annotated[UserSession, Depends(require_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> dict[str, Any]:
    if await session.get(Device, device_id) is None:
        raise HTTPException(404, "Unknown device")
    return await configure_pulse(device_id, zone_id)


@app.patch("/api/devices/{device_id}/zones/{zone_id}/pulse")
async def update_zone_pulse(
    device_id: str,
    zone_id: Annotated[int, Path(ge=1, le=5)],
    request: PulseRequest,
    user: Annotated[UserSession, Depends(require_operator)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> dict[str, Any]:
    if await session.get(Device, device_id) is None:
        raise HTTPException(404, "Unknown device")
    await guard_conflicting_write(session, device_id, user, "config.set")
    return await configure_pulse(device_id, zone_id, request)


def telegram_delivery_dict(delivery: TelegramDelivery) -> dict[str, Any]:
    return {
        "eventId": delivery.event_id,
        "deviceId": delivery.device_id,
        "requestId": delivery.request_id,
        "kind": delivery.kind,
        "status": delivery.status,
        "updateSequence": delivery.update_sequence,
        "attempt": delivery.attempt,
        "deviceUptimeMs": delivery.device_uptime_ms,
        "pendingCount": delivery.pending_count,
        "httpStatus": delivery.http_status,
        "errorStage": delivery.error_stage,
        "telegramErrorCode": delivery.telegram_error_code,
        "telegramMessageId": delivery.telegram_message_id,
        "firstObservedAt": delivery.first_observed_at.isoformat(),
        "updatedAt": delivery.updated_at.isoformat(),
        "sentAt": delivery.sent_at.isoformat() if delivery.sent_at else None,
    }


@app.get("/api/devices/{device_id}/telegram/deliveries")
async def get_telegram_deliveries(
    device_id: str,
    _: Annotated[UserSession, Depends(require_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    limit: int = Query(default=50, ge=1, le=200),
) -> list[dict[str, Any]]:
    if await session.get(Device, device_id) is None:
        raise HTTPException(status_code=404, detail="Unknown device")
    result = await session.execute(
        select(TelegramDelivery)
        .where(TelegramDelivery.device_id == device_id)
        .order_by(TelegramDelivery.updated_at.desc())
        .limit(limit)
    )
    return [telegram_delivery_dict(delivery) for delivery in result.scalars()]


HISTORY_METRICS = {
    "moisturePercent": "moisture_percent",
    "raw": "raw",
    "filteredRaw": "filtered_raw",
    "wateringOnMs": "watering_on_ms_this_cycle",
}


@app.get("/api/devices/{device_id}/history")
async def get_history(
    device_id: str,
    _: Annotated[UserSession, Depends(require_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    from_time: datetime = Query(alias="from"),
    to_time: datetime = Query(alias="to"),
    zone_id: int = Query(default=1, ge=1, le=16),
    metric: str = Query(default="moisturePercent"),
    bucket_seconds: int = Query(default=300, ge=10, le=86400),
) -> dict[str, Any]:
    if metric not in HISTORY_METRICS:
        raise HTTPException(status_code=400, detail="Unsupported metric")
    if to_time <= from_time or to_time - from_time > timedelta(days=366):
        raise HTTPException(status_code=400, detail="Invalid history range")
    column = HISTORY_METRICS[metric]
    query = text(
        f"""
        SELECT
          date_bin(INTERVAL '1 second' * :bucket_seconds, received_at, TIMESTAMPTZ '2000-01-01') AS bucket,
          AVG({column}) AS average,
          MIN({column}) AS minimum,
          MAX({column}) AS maximum,
          COUNT(*) AS samples
        FROM zone_samples
        WHERE device_id = :device_id AND zone_id = :zone_id
          AND received_at >= :from_time AND received_at <= :to_time
        GROUP BY bucket
        ORDER BY bucket
        """
    )
    result = await session.execute(
        query,
        {
            "bucket_seconds": bucket_seconds,
            "device_id": device_id,
            "zone_id": zone_id,
            "from_time": from_time,
            "to_time": to_time,
        },
    )
    return {
        "deviceId": device_id,
        "zoneId": zone_id,
        "metric": metric,
        "bucketSeconds": bucket_seconds,
        "points": [
            {
                "timestamp": row.bucket.isoformat(),
                "average": float(row.average),
                "minimum": float(row.minimum),
                "maximum": float(row.maximum),
                "samples": row.samples,
            }
            for row in result
        ],
    }


@app.get("/api/devices/{device_id}/soil-probe/history")
async def get_soil_probe_history(
    device_id: str,
    _: Annotated[UserSession, Depends(require_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    from_time: datetime = Query(alias="from"),
    to_time: datetime = Query(alias="to"),
    bucket_seconds: int = Query(default=300, ge=10, le=86400),
) -> dict[str, Any]:
    if to_time <= from_time or to_time - from_time > timedelta(days=366):
        raise HTTPException(status_code=400, detail="Invalid history range")
    result = await session.execute(
        text(
            """
            SELECT
              layer,
              date_bin(INTERVAL '1 second' * :bucket_seconds, received_at, TIMESTAMPTZ '2000-01-01') AS bucket,
              AVG(moisture_percent) AS average,
              MIN(moisture_percent) AS minimum,
              MAX(moisture_percent) AS maximum,
              COUNT(*) AS samples
            FROM soil_probe_samples
            WHERE device_id = :device_id AND received_at >= :from_time AND received_at <= :to_time
            GROUP BY layer, bucket
            ORDER BY layer, bucket
            """
        ),
        {"bucket_seconds": bucket_seconds, "device_id": device_id, "from_time": from_time, "to_time": to_time},
    )
    layers: dict[int, list[dict[str, Any]]] = {}
    for row in result:
        layers.setdefault(row.layer, []).append({
            "timestamp": row.bucket.isoformat(), "average": float(row.average),
            "minimum": float(row.minimum), "maximum": float(row.maximum), "samples": row.samples,
        })
    return {
        "deviceId": device_id, "bucketSeconds": bucket_seconds,
        "layers": [{"layer": layer, "points": points} for layer, points in sorted(layers.items())],
    }


@app.get("/api/devices/{device_id}/events")
async def get_events(
    device_id: str,
    _: Annotated[UserSession, Depends(require_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    from_time: datetime = Query(alias="from"),
    to_time: datetime = Query(alias="to"),
    zone_id: int | None = Query(default=None, ge=1, le=16),
) -> list[dict[str, Any]]:
    statement = select(WateringEvent).where(
        WateringEvent.device_id == device_id,
        WateringEvent.started_at >= from_time,
        WateringEvent.started_at <= to_time,
    )
    if zone_id is not None:
        statement = statement.where(WateringEvent.zone_id == zone_id)
    result = await session.execute(statement.order_by(WateringEvent.started_at.desc()).limit(500))
    return [
        {
            "id": event.id,
            "zoneId": event.zone_id,
            "startedAt": event.started_at.isoformat(),
            "endedAt": event.ended_at.isoformat() if event.ended_at else None,
            "durationMs": event.duration_ms,
            "source": event.source,
            "status": event.status,
        }
        for event in result.scalars()
    ]


@app.get("/api/devices/{device_id}/history.csv")
async def export_history(
    device_id: str,
    _: Annotated[UserSession, Depends(require_user)],
    from_time: datetime = Query(alias="from"),
    to_time: datetime = Query(alias="to"),
    zone_id: int | None = Query(default=None, ge=1, le=16),
) -> StreamingResponse:
    if from_time.tzinfo is None or to_time.tzinfo is None or to_time <= from_time or to_time - from_time > timedelta(days=366):
        raise HTTPException(status_code=400, detail="Invalid history range")
    return StreamingResponse(
        history_csv(device_id, zone_id, from_time, to_time),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="watering-history.csv"'},
    )


def command_wire_message(command: Command) -> dict[str, Any]:
    payload = {
        **command.parameters,
        "type": command.command,
        "schemaVersion": 1,
        "deviceId": command.device_id,
        "requestId": command.id,
    }
    if command.command in {"zone.water", "telegram.debug.send"} and "expiresAtEpoch" not in payload:
        payload["expiresAtEpoch"] = int(utcnow().timestamp()) + 60
    return payload


def supports_manual_telegram_debug(firmware_version: str | None) -> bool:
    if firmware_version is None:
        return False
    try:
        parts = tuple(int(part) for part in firmware_version.split("."))
    except ValueError:
        return False
    return (parts + (0, 0, 0))[:3] >= (0, 5, 1)


@app.post("/api/devices/{device_id}/commands", status_code=202)
async def create_command(
    device_id: str,
    request: CommandRequest,
    user: Annotated[UserSession, Depends(require_operator)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> dict[str, Any]:
    device = await session.get(Device, device_id)
    if device is None:
        raise HTTPException(status_code=404, detail="Unknown device")
    await guard_conflicting_write(session, device_id, user, request.command)
    if request.command == "fault.clear":
        raise HTTPException(409, "Use channel recovery to clear a fault and keep the channel paused.")
    # Deadlines are fixed at creation; never grant old watering a new deadline
    # when a controller reconnects.
    parameters = dict(request.parameters)
    if request.command in {"zone.water", "telegram.debug.send"}:
        parameters["expiresAtEpoch"] = min(parameters.get("expiresAtEpoch", int(utcnow().timestamp()) + 30), int(utcnow().timestamp()) + 30)
        parameters["expectedBootId"] = device.boot_id
    command = Command(id=str(uuid4()), device_id=device_id, command=request.command, parameters=parameters, status="queued")
    if request.command == "telegram.hourlySilent.set" and not supports_hourly_silent(device.firmware_version):
        raise HTTPException(409, "Firmware 0.6.0 or newer is required for silent hourly updates")
    session.add(command)
    await session.commit()
    if await device_hub.send(device_id, command_wire_message(command)):
        command.status = "sent"
        command.sent_at = utcnow()
        await session.commit()
    return {"commandId": command.id, "status": command.status}


@app.post("/api/devices/{device_id}/zones/{zone_id}/recovery")
async def recover_channel(
    device_id: str,
    zone_id: Annotated[int, Path(ge=1, le=16)],
    request: RecoveryRequest,
    user: Annotated[UserSession, Depends(require_operator)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> dict[str, Any]:
    device = await session.get(Device, device_id)
    if device is None:
        raise HTTPException(404, "Unknown device")
    await guard_conflicting_write(session, device_id, user, "zone.resume")
    if not supports_paused_recovery(device.firmware_version):
        raise HTTPException(409, "Firmware 0.7.0 or newer is required to clear and keep paused.")
    if device_id not in await device_hub.connected_ids():
        raise HTTPException(409, "Controller is offline. Recovery is available only while connected.")
    latest = (await session.execute(latest_telemetry_query(device_id))).scalar_one_or_none()
    return await recover_zone(session, device, latest, zone_id, request, user, utcnow())


@app.patch("/api/devices/{device_id}/telegram/hourly-silent")
async def set_telegram_hourly_silent(
    device_id: str,
    request: HourlySilentRequest,
    user: Annotated[UserSession, Depends(require_operator)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> dict[str, Any]:
    device = await session.get(Device, device_id)
    if device is None:
        raise HTTPException(404, "Unknown device")
    await guard_conflicting_write(session, device_id, user, "telegram.hourlySilent.set")
    if not supports_hourly_silent(device.firmware_version):
        raise HTTPException(409, "Firmware 0.6.0 or newer is required for silent hourly updates")
    return await configure_hourly_silent(device_id, request.enabled)


@app.post("/api/devices/{device_id}/telegram/debug", status_code=202)
async def send_telegram_debug(
    device_id: str,
    user: Annotated[UserSession, Depends(require_operator)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> dict[str, Any]:
    device = await session.get(Device, device_id)
    if device is None:
        raise HTTPException(status_code=404, detail="Unknown device")
    await guard_conflicting_write(session, device_id, user, "telegram.debug.send")
    if not supports_manual_telegram_debug(device.firmware_version):
        raise HTTPException(
            status_code=409,
            detail="Firmware 0.5.1 or newer is required for manual Telegram debug",
        )
    if device_id not in await device_hub.connected_ids():
        raise HTTPException(status_code=409, detail="Controller is offline")
    command = Command(
        id=str(uuid4()),
        device_id=device_id,
        command="telegram.debug.send",
        parameters={"expiresAtEpoch": int(utcnow().timestamp()) + 60},
        status="queued",
    )
    session.add(command)
    await session.commit()
    if not await device_hub.send(device_id, command_wire_message(command)):
        command.status = "failed"
        command.result = "Controller disconnected before command delivery"
        await session.commit()
        raise HTTPException(status_code=409, detail="Controller disconnected")
    command.status = "sent"
    command.sent_at = utcnow()
    await session.commit()
    return {"commandId": command.id, "status": command.status}


async def deliver_queued_commands(device_id: str) -> None:
    async with SessionLocal() as session:
        result = await session.execute(
            select(Command).where(Command.device_id == device_id, Command.status == "queued").order_by(Command.created_at)
        )
        for command in result.scalars():
            if command.command not in {"telemetry.request", "config.get"}:
                try:
                    await guard_conflicting_write(session, device_id, None, command.command, queued=True)
                except HTTPException as exc:
                    command.status = "failed"
                    command.result = exc.detail
                    continue
            if command.command == "zone.water":
                device = await session.get(Device, device_id)
                expires = command.parameters.get("expiresAtEpoch")
                if (type(expires) is not int or expires <= int(utcnow().timestamp()) or
                    command.parameters.get("expectedBootId") != device.boot_id):
                    command.status = "failed"
                    command.result = "Queued watering expired or belongs to a previous controller boot."
                    continue
            if command.command in UNSAFE_QUEUED_RECOVERY_COMMANDS:
                command.status = "failed"
                command.result = "Recovery cannot be delivered after reconnecting. Review current channel state and try again."
                continue
            if not await device_hub.send(device_id, command_wire_message(command)):
                break
            command.status = "sent"
            command.sent_at = utcnow()
        await session.commit()


async def record_hello(hello: DeviceHello) -> None:
    observed_at = utcnow()
    async with SessionLocal() as session:
        device = await session.get(Device, hello.device_id)
        if device is None:
            device = Device(id=hello.device_id)
            session.add(device)
        device.firmware_version = hello.firmware_version
        device.boot_id = hello.boot_id
        device.schema_version = hello.schema_version
        device.config_revision = hello.config_revision
        device.automatic_watering_enabled = hello.automatic_watering_enabled
        device.last_seen_at = observed_at
        await session.flush()
        await store_state(session, hello.device_id, hello.boot_id, hello.diagnostics_version, hello.debug, observed_at)
        await close_interrupted_telegram_deliveries(
            session, hello.device_id, hello.boot_id, observed_at
        )
        await session.commit()


def interrupted_telegram_deliveries_query(device_id: str, boot_id: str):
    return select(TelegramDelivery).where(
        TelegramDelivery.device_id == device_id,
        TelegramDelivery.status.in_(("queued", "sending", "retry_scheduled")),
        ~TelegramDelivery.event_id.startswith(f"{boot_id}:"),
    )


async def close_interrupted_telegram_deliveries(
    session: AsyncSession, device_id: str, boot_id: str, observed_at: datetime
) -> None:
    result = await session.execute(
        interrupted_telegram_deliveries_query(device_id, boot_id)
    )
    for delivery in result.scalars():
        delivery.status = "dropped"
        delivery.update_sequence += 1
        delivery.error_stage = "controller_restart"
        delivery.updated_at = observed_at
        if delivery.request_id:
            command = await session.get(Command, delivery.request_id)
            if command is not None and command.device_id == device_id:
                command.status = "failed"
                command.result = "Controller restarted during Telegram delivery"


async def update_watering_event(
    session: AsyncSession,
    device_id: str,
    zone_id: int,
    relay_on: bool,
    received_at: datetime,
    source: str = "automatic",
) -> None:
    previous_result = await session.execute(
        select(ZoneSample)
        .where(ZoneSample.device_id == device_id, ZoneSample.zone_id == zone_id)
        .order_by(ZoneSample.id.desc())
        .limit(1)
    )
    previous = previous_result.scalar_one_or_none()
    previous_on = previous.relay_on if previous is not None else False
    if relay_on and not previous_on:
        session.add(WateringEvent(device_id=device_id, zone_id=zone_id, started_at=received_at, source=source, status="running"))
    elif not relay_on and previous_on:
        event_result = await session.execute(
            select(WateringEvent)
            .where(WateringEvent.device_id == device_id, WateringEvent.zone_id == zone_id, WateringEvent.status == "running")
            .order_by(WateringEvent.id.desc())
            .limit(1)
        )
        event = event_result.scalar_one_or_none()
        if event is not None:
            event.ended_at = received_at
            event.duration_ms = max(0, int((received_at - event.started_at).total_seconds() * 1000))
            event.status = "completed"


async def update_main_tank_state(
    session: AsyncSession,
    device_id: str,
    is_low: bool | None,
    received_at: datetime,
) -> None:
    if is_low is None:
        return

    state = await session.get(MainTankState, device_id)
    if state is None:
        session.add(
            MainTankState(
                device_id=device_id,
                is_low=is_low,
                last_changed_at=received_at,
                last_reported_at=received_at,
            )
        )
        return

    state.last_reported_at = received_at
    if state.is_low != is_low:
        state.is_low = is_low
        state.last_changed_at = received_at


async def record_telemetry(message: TelemetryMessage) -> dict[str, Any] | None:
    received_at = utcnow()
    async with SessionLocal() as session:
        device = await session.get(Device, message.device_id)
        if device is None:
            return None
        device.boot_id = message.boot_id
        device.config_revision = message.config_revision
        device.last_seen_at = received_at
        await store_state(session, message.device_id, message.boot_id, message.diagnostics_version, message.debug, received_at)
        # Injected decisions never enter normal samples, tank transitions or
        # watering events. The diagnostic snapshot/ring captures that pipeline.
        if message.simulation or (message.debug is not None and message.debug.mode == "simulation"):
            await session.commit()
            return await latest_snapshot(session, device)
        sample = TelemetrySample(
            device_id=message.device_id,
            boot_id=message.boot_id,
            sequence=message.sequence,
            uptime_ms=message.uptime_ms,
            config_revision=message.config_revision,
            wifi_rssi=message.wifi_rssi,
            received_at=received_at,
            payload=message.model_dump(by_alias=True),
        )
        session.add(sample)
        try:
            await session.flush()
            await update_main_tank_state(
                session, message.device_id, message.main_tank_low, received_at
            )
            for zone in message.zones:
                await update_watering_event(session, message.device_id, zone.id, zone.relay_on, received_at,
                    source="diagnostic" if message.debug is not None and message.debug.mode == "hardware" else "automatic")
                session.add(
                    ZoneSample(
                        telemetry_id=sample.id,
                        device_id=message.device_id,
                        zone_id=zone.id,
                        received_at=received_at,
                        raw=zone.raw,
                        filtered_raw=zone.filtered_raw,
                        moisture_percent=zone.relative_moisture_percent,
                        sensor_valid=zone.sensor_valid,
                        phase=zone.phase,
                        relay_on=zone.relay_on,
                        watering_on_ms_this_cycle=zone.watering_on_ms_this_cycle,
                        fault=zone.fault,
                    )
                )
            # Only fresh probe readings enter history; a stale layer repeats an old value.
            for layer in message.soil_probe.layers if message.soil_probe else []:
                if layer.fresh and layer.moisture_percent is not None:
                    session.add(SoilProbeSample(
                        telemetry_id=sample.id, device_id=message.device_id, layer=layer.layer,
                        received_at=received_at, moisture_percent=layer.moisture_percent,
                    ))
            await session.commit()
        except IntegrityError:
            await session.rollback()
            return None
        device = await session.get(Device, message.device_id)
        return await latest_snapshot(session, device)


async def record_command_ack(device_id: str, message: CommandAck) -> None:
    async with SessionLocal() as session:
        command = await session.get(Command, message.request_id)
        if command is None or command.device_id != device_id or message.device_id != device_id or message.command != command.command:
            return
        if command.command in RECOVERY_COMMANDS:
            # The waiting recovery request validates and saves its own outcome.
            # A later duplicate ACK must never turn a rejected or uncertain
            # recovery into a confirmed one.
            return
        command.status = "acknowledged" if message.status in {"accepted", "duplicate"} else "rejected"
        command.result = message.message
        command.acknowledged_at = utcnow()
        await session.commit()


async def record_telegram_delivery(
    device_id: str, message: TelegramDeliveryMessage
) -> dict[str, Any] | None:
    observed_at = utcnow()
    async with SessionLocal() as session:
        if await session.get(Device, device_id) is None:
            return None
        delivery = await session.get(TelegramDelivery, message.event_id)
        applied = False
        if delivery is None:
            delivery = TelegramDelivery(
                event_id=message.event_id,
                device_id=device_id,
                request_id=message.request_id,
                kind=message.kind,
                status=message.status,
                update_sequence=message.update_sequence,
                attempt=message.attempt,
                device_uptime_ms=message.uptime_ms,
                pending_count=message.pending_count,
                http_status=message.http_status,
                error_stage=message.error_stage,
                telegram_error_code=message.telegram_error_code,
                telegram_message_id=message.telegram_message_id,
                first_observed_at=observed_at,
                updated_at=observed_at,
                sent_at=observed_at if message.status == "sent" else None,
            )
            session.add(delivery)
            applied = True
        elif message.update_sequence >= delivery.update_sequence:
            delivery.request_id = message.request_id or delivery.request_id
            delivery.kind = message.kind
            delivery.status = message.status
            delivery.update_sequence = message.update_sequence
            delivery.attempt = message.attempt
            delivery.device_uptime_ms = message.uptime_ms
            delivery.pending_count = message.pending_count
            delivery.http_status = message.http_status
            delivery.error_stage = message.error_stage
            delivery.telegram_error_code = message.telegram_error_code
            delivery.telegram_message_id = message.telegram_message_id
            delivery.updated_at = observed_at
            if message.status == "sent":
                delivery.sent_at = observed_at
            applied = True
        if applied and message.request_id:
            command = await session.get(Command, message.request_id)
            if command is not None and command.device_id == device_id:
                command.result = f"Telegram delivery {message.status}"
        await session.commit()
        return telegram_delivery_dict(delivery)


def valid_device_authorization(websocket: WebSocket) -> bool:
    supplied = websocket.headers.get("authorization", "")
    expected = f"Bearer {settings.device_shared_token}"
    return hmac.compare_digest(supplied, expected)


@app.websocket("/ws/device")
async def device_websocket(websocket: WebSocket) -> None:
    await websocket.accept()
    if not valid_device_authorization(websocket):
        await websocket.close(code=4001, reason="Authentication failed")
        return
    device_id: str | None = None
    try:
        try:
            hello = DeviceHello.model_validate(
                await asyncio.wait_for(websocket.receive_json(), timeout=settings.hello_timeout_seconds)
            )
        except (TimeoutError, ValidationError):
            await websocket.close(code=4000, reason="A valid device.hello message is required")
            return
        except ValueError as exc:
            logger.warning("device JSON parsing error device_id=%s error_type=%s position=%s",
                           device_id, type(exc).__name__, getattr(exc, "pos", None))
            await websocket.close(code=4000, reason="A valid device.hello message is required")
            return
        device_id = hello.device_id
        await record_hello(hello)
        await device_hub.register(device_id, websocket)
        await websocket.send_json(
            {
                "type": "device.ready",
                "schemaVersion": hello.schema_version,
                "deviceId": device_id,
                "serverTime": utcnow().isoformat(),
                "configRevision": settings.server_config_version,
            }
        )
        await deliver_queued_commands(device_id)
        requested_revision = hello.config_revision
        async def request_configuration():
            await websocket.send_json({"type": "config.get", "schemaVersion": hello.schema_version,
                                       "deviceId": device_id, "requestId": str(uuid4())})
        await request_configuration()
        async with SessionLocal() as session:
            device = await session.get(Device, device_id)
            await dashboard_hub.broadcast({"type": "device.status", "device": await latest_snapshot(session, device)})
        logger.info("device connected device_id=%s", device_id)

        while True:
            raw = await websocket.receive_json()
            message_type = raw.get("type") if isinstance(raw, dict) else None
            try:
                if message_type == "telemetry":
                    telemetry = TelemetryMessage.model_validate(raw)
                    if telemetry.device_id != device_id or telemetry.boot_id != hello.boot_id:
                        await websocket.close(code=4003, reason="Device or boot ID changed")
                        return
                    if telemetry.config_revision != requested_revision:
                        requested_revision = telemetry.config_revision
                        await request_configuration()
                    snapshot = await record_telemetry(telemetry)
                    if snapshot is not None:
                        await dashboard_hub.broadcast({"type": "telemetry", "device": snapshot})
                elif message_type == "command.ack":
                    ack = CommandAck.model_validate(raw)
                    if ack.device_id == device_id:
                        device_hub.resolve_reply(websocket, raw)
                        await record_command_ack(device_id, ack)
                elif message_type == "debug.snapshot":
                    snapshot_message = DebugSnapshot.model_validate(raw)
                    if snapshot_message.deviceId != device_id or snapshot_message.bootId != hello.boot_id:
                        await websocket.close(code=4003, reason="Diagnostic device or boot ID changed")
                        return
                    async with SessionLocal() as session:
                        await record_snapshot(session, snapshot_message)
                    device_hub.resolve_reply(websocket, raw)
                elif message_type == "debug.action":
                    action_message = DebugAction.model_validate(raw)
                    if action_message.deviceId != device_id or action_message.bootId != hello.boot_id:
                        await websocket.close(code=4003, reason="Diagnostic device or boot ID changed")
                        return
                    async with SessionLocal() as session:
                        await record_action(session, action_message)
                elif message_type == "telegram.delivery":
                    delivery_message = TelegramDeliveryMessage.model_validate(raw)
                    if delivery_message.device_id != device_id:
                        await websocket.close(code=4003, reason="Device ID changed")
                        return
                    delivery = await record_telegram_delivery(device_id, delivery_message)
                    await websocket.send_json(
                        {
                            "type": "telegram.delivery.ack",
                            "schemaVersion": delivery_message.schema_version,
                            "deviceId": device_id,
                            "eventId": delivery_message.event_id,
                            "updateSequence": delivery_message.update_sequence,
                        }
                    )
                    if delivery is not None:
                        await dashboard_hub.broadcast(
                            {"type": "telegram.delivery", "delivery": delivery}
                        )
                elif message_type == "config.snapshot":
                    configuration = ConfigurationSnapshot.model_validate(raw)
                    if configuration.deviceId != device_id:
                        await websocket.close(code=4003, reason="Device ID changed")
                        return
                    device_hub.resolve_reply(websocket, raw)
                    async with SessionLocal() as session:
                        await session.execute(save_configuration_query(configuration))
                        await session.commit()
                        device = await session.get(Device, device_id)
                        await dashboard_hub.broadcast({"type": "device.status", "device": await latest_snapshot(session, device)})
                elif message_type == "config.ack":
                    ack = ConfigurationAck.model_validate(raw)
                    if ack.deviceId != device_id:
                        await websocket.close(code=4003, reason="Device ID changed")
                        return
                    device_hub.resolve_reply(websocket, raw)
                    logger.info("device configuration message device_id=%s type=%s", device_id, message_type)
                else:
                    logger.warning("unsupported device message device_id=%s type=%s", device_id, message_type)
            except ValidationError as exc:
                logger.warning("invalid device message device_id=%s errors=%s", device_id, exc.errors(include_url=False))
    except WebSocketDisconnect as exc:
        logger.info("device WebSocket closed device_id=%s close_code=%s", device_id, exc.code)
    except ValueError as exc:
        logger.warning("device JSON parsing error device_id=%s error_type=%s position=%s",
                       device_id, type(exc).__name__, getattr(exc, "pos", None))
    finally:
        if device_id is not None:
            await device_hub.unregister(device_id, websocket)
            async with SessionLocal() as session:
                device = await session.get(Device, device_id)
                if device is not None:
                    await dashboard_hub.broadcast({"type": "device.status", "device": await latest_snapshot(session, device)})
            logger.info("device disconnected device_id=%s", device_id)


@app.websocket("/ws/dashboard")
async def dashboard_websocket(websocket: WebSocket) -> None:
    raw_token = websocket.cookies.get(settings.session_cookie_name)
    async with SessionLocal() as session:
        user = await lookup_user_session(session, raw_token)
        if user is None:
            await websocket.accept()
            await websocket.close(code=4401, reason="Authentication required")
            return
        snapshots = await all_snapshots(session)
    await websocket.accept()
    await dashboard_hub.register(websocket)
    await websocket.send_json({"type": "snapshot", "devices": snapshots})
    try:
        while True:
            message = await websocket.receive_json()
            if isinstance(message, dict) and message.get("type") == "ping":
                await websocket.send_json({"type": "pong", "serverTime": utcnow().isoformat()})
    except (WebSocketDisconnect, ValueError):
        pass
    finally:
        await dashboard_hub.unregister(websocket)
