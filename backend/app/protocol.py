from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from app.diagnostics_protocol import DebugSession


class DeviceHello(BaseModel):
    model_config = ConfigDict(extra="ignore")
    type: Literal["device.hello"]
    schema_version: int = Field(alias="schemaVersion", ge=1)
    device_id: str = Field(alias="deviceId", min_length=1, max_length=100, pattern=r"^[A-Za-z0-9._-]+$")
    firmware_version: str = Field(alias="firmwareVersion", max_length=100)
    boot_id: str = Field(alias="bootId", min_length=1, max_length=100)
    config_revision: int = Field(alias="configRevision", ge=0)
    automatic_watering_enabled: bool = Field(alias="automaticWateringEnabled")
    uptime_ms: int = Field(alias="uptimeMs", ge=0)
    diagnostics_version: Literal[1] | None = Field(default=None, alias="diagnosticsVersion")
    debug: DebugSession | None = None
    direct_telegram: bool = Field(default=False, alias="directTelegram")
    telegram_debug_enabled: bool = Field(default=False, alias="telegramDebugEnabled")
    telegram_hourly_silent: bool = Field(default=False, alias="telegramHourlySilent")
    telegram_configured: bool = Field(default=False, alias="telegramConfigured")
    telegram_worker_running: bool = Field(default=False, alias="telegramWorkerRunning")
    telegram_time_ready: bool = Field(default=False, alias="telegramTimeReady")

    @model_validator(mode="after")
    def validate_diagnostics(self):
        if (self.diagnostics_version == 1) != (self.debug is not None):
            raise ValueError("Diagnostics capability and session state must be reported together")
        return self


class ZoneTelemetry(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: int = Field(ge=1, le=16)
    raw: int
    filtered_raw: int = Field(alias="filteredRaw")
    relative_moisture_percent: float = Field(alias="relativeMoisturePercent")
    sensor_valid: bool = Field(alias="sensorValid")
    phase: str = Field(max_length=40)
    relay_on: bool = Field(alias="relayOn")
    watering_on_ms_this_cycle: int = Field(alias="wateringOnMsThisCycle", ge=0)
    fault: str | None = Field(default=None, max_length=100)
    paused: bool = Field(default=False, strict=True)
    recovery_generation: int = Field(default=0, alias="recoveryGeneration", strict=True, ge=0, le=4294967295)


class SoilProbeLayer(BaseModel):
    model_config = ConfigDict(extra="ignore")
    layer: int = Field(ge=1, le=5)
    address: int = Field(ge=1, le=254)
    moisture_percent: float | None = Field(default=None, alias="moisturePercent", ge=0, le=100)
    age_ms: int | None = Field(default=None, alias="ageMs", ge=0)
    fresh: bool
    status: str = Field(max_length=20)
    ok_count: int = Field(default=0, alias="okCount", ge=0)
    error_count: int = Field(default=0, alias="errorCount", ge=0)


class SoilProbeTelemetry(BaseModel):
    model_config = ConfigDict(extra="ignore")
    zone_id: int = Field(alias="zoneId", ge=1, le=16)
    driving_layer: int = Field(alias="drivingLayer", ge=1, le=5)
    started: bool
    layers: list[SoilProbeLayer] = Field(min_length=1, max_length=5)


class TelemetryMessage(BaseModel):
    model_config = ConfigDict(extra="ignore")
    type: Literal["telemetry"]
    schema_version: int = Field(alias="schemaVersion", ge=1)
    device_id: str = Field(alias="deviceId", min_length=1, max_length=100)
    boot_id: str = Field(alias="bootId", min_length=1, max_length=100)
    sequence: int = Field(ge=1)
    uptime_ms: int = Field(alias="uptimeMs", ge=0)
    config_revision: int = Field(alias="configRevision", ge=0)
    wifi_rssi: int = Field(alias="wifiRssi", ge=-127, le=0)
    diagnostics_version: Literal[1] | None = Field(default=None, alias="diagnosticsVersion")
    debug: DebugSession | None = None
    simulation: bool = Field(default=False, strict=True)
    main_tank_low: bool | None = Field(default=None, alias="mainTankLow")
    direct_telegram: bool = Field(default=False, alias="directTelegram")
    telegram_debug_enabled: bool = Field(default=False, alias="telegramDebugEnabled")
    telegram_hourly_silent: bool = Field(default=False, alias="telegramHourlySilent")
    telegram_configured: bool = Field(default=False, alias="telegramConfigured")
    telegram_pending_messages: int = Field(default=0, alias="telegramPendingMessages", ge=0, le=255)
    telegram_last_send_succeeded: bool = Field(default=False, alias="telegramLastSendSucceeded")
    telegram_worker_running: bool = Field(default=False, alias="telegramWorkerRunning")
    telegram_time_ready: bool = Field(default=False, alias="telegramTimeReady")
    telegram_last_failure_stage: str | None = Field(default=None, alias="telegramLastFailureStage", max_length=40)
    zones: list[ZoneTelemetry] = Field(min_length=1, max_length=16)
    soil_probe: SoilProbeTelemetry | None = Field(default=None, alias="soilProbe")

    @model_validator(mode="after")
    def validate_diagnostics(self):
        if (self.diagnostics_version == 1) != (self.debug is not None):
            raise ValueError("Diagnostics capability and session state must be reported together")
        return self


class TelegramDeliveryMessage(BaseModel):
    model_config = ConfigDict(extra="ignore")
    type: Literal["telegram.delivery"]
    schema_version: int = Field(alias="schemaVersion", ge=1)
    device_id: str = Field(alias="deviceId", min_length=1, max_length=100)
    event_id: str = Field(alias="eventId", min_length=1, max_length=100)
    request_id: str | None = Field(default=None, alias="requestId", max_length=100)
    update_sequence: int = Field(alias="updateSequence", ge=1)
    kind: Literal[
        "tank_low", "tank_restored", "pump_started", "hourly_debug", "manual_debug",
        "maximum_watering_fault", "fault_cleared_paused", "channel_resumed",
    ]
    status: Literal["queued", "sending", "retry_scheduled", "sent", "dropped"]
    attempt: int = Field(ge=0, le=255)
    uptime_ms: int = Field(alias="uptimeMs", ge=0)
    pending_count: int = Field(default=0, alias="pendingCount", ge=0, le=255)
    http_status: int | None = Field(default=None, alias="httpStatus", ge=-32768, le=999)
    error_stage: str | None = Field(default=None, alias="errorStage", max_length=40)
    telegram_error_code: int | None = Field(default=None, alias="telegramErrorCode")
    telegram_message_id: int | None = Field(default=None, alias="telegramMessageId")


class CommandAck(BaseModel):
    model_config = ConfigDict(extra="ignore")
    type: Literal["command.ack"]
    schema_version: int = Field(alias="schemaVersion", ge=1)
    device_id: str = Field(alias="deviceId", min_length=1, max_length=100)
    request_id: str = Field(alias="requestId", min_length=1, max_length=100)
    command: str = Field(max_length=100)
    status: Literal["accepted", "rejected", "duplicate"]
    message: str | None = Field(default=None, max_length=2000)


class CommandRequest(BaseModel):
    command: Literal["zone.water", "zone.stop", "system.stopAll", "fault.clear", "telemetry.request", "config.get", "config.set", "telegram.debug.set", "telegram.debug.send", "telegram.hourlySilent.set"]
    parameters: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_hourly_silent(self):
        expires = self.parameters.get("expiresAtEpoch")
        if expires is not None and (type(expires) is not int or expires < 0):
            raise ValueError("expiresAtEpoch must be an integer UTC deadline")
        if self.command == "telegram.hourlySilent.set" and type(self.parameters.get("enabled")) is not bool:
            raise ValueError("enabled must be a boolean")
        return self
