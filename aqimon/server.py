"""Core server module."""
import sqlite3
from contextlib import asynccontextmanager

from fastapi import FastAPI, Depends, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi_utilities import repeat_every
from pydantic import BaseModel
from starlette.responses import FileResponse
import uvicorn
import databases
from pathlib import Path
from datetime import datetime, timedelta
from .database import (
    get_all_reads,
    get_all_epa_aqis,
    get_latest_read,
    get_latest_epa_aqi,
    add_read,
    add_device,
    add_epa_read,
    get_averaged_reads,
    create_tables,
    clean_old,
    ReadLogEntry,
    EpaAqiLogEntry,
    add_device_status, get_status_id, add_device_error,
)
from .read import AqiRead, Reader
from . import aqi_common
from .config import Config, get_config_from_env
import logging
from functools import lru_cache
from dataclasses import dataclass
from typing import Optional, List

log = logging.getLogger(__name__)


class ForeignKeyConnection(sqlite3.Connection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.execute("PRAGMA foreign_keys = ON;")

@asynccontextmanager
async def lifespan(app: FastAPI):
    config = get_config_from_env()
    # Create path if it doesn't exist
    Path(config.database_path).parent.mkdir(parents=True, exist_ok=True)
    db = databases.Database(f"sqlite+aiosqlite:///{config.database_path}", factory=ForeignKeyConnection)
    # Connect to db and create all tables
    await db.connect()
    await create_tables(db)
    # Set shared app state for db
    app.state.database = db

    yield

    # Shutdown: clean up resources
    await db.disconnect()


app = FastAPI(lifespan=lifespan)

project_root = Path(__file__).parent.resolve()
static_dir = project_root / "static"
app.mount("/static", StaticFiles(directory=static_dir), name="static")

POLLUTANT_MAP = {aqi_common.Pollutant.PM_10: "PM10", aqi_common.Pollutant.PM_25: "PM25"}


@dataclass
class ScheduledReader:
    """Simple state wrapper to track reader, and next schedule time."""

    next_schedule: Optional[datetime]
    reader: Reader


@lru_cache(maxsize=1)
def get_config():
    """Retrieve config from environment.

    Uses LRU cache to simulate a singleton.
    """
    return get_config_from_env()


def get_database(request: Request) -> databases.Database:
    """Retrieve database instance."""
    return request.app.state.database


def convert_all_to_view_dict(reads: List[ReadLogEntry], epas: List[EpaAqiLogEntry]):
    """Convert data result to dictionary for view."""
    view = {
        "reads": [{"t": int(x.event_time.timestamp()), "pm25": x.pm25, "pm10": x.pm10} for x in reads],
        "epas": [{"t": int(x.event_time.timestamp()), "epa": x.epa_aqi} for x in epas],
    }
    return view


@app.get("/", response_class=HTMLResponse)
async def home():
    """Return the index page."""
    return FileResponse(static_dir / "index.html")


@app.get("/api/sensor_data")
async def all_data(
    database: databases.Database = Depends(get_database),
    window: str = "all",
):
    """Retrieve sensor data for the given window."""
    window_delta = None
    if window == "hour":
        window_delta = timedelta(hours=1)
    elif window == "day":
        window_delta = timedelta(days=1)
    elif window == "week":
        window_delta = timedelta(weeks=1)
    if window_delta:
        all_reads = await get_all_reads(database, datetime.now() - window_delta)
        all_epas = await get_all_epa_aqis(database, datetime.now() - window_delta)
    else:
        all_reads = await get_all_reads(database, None)
        all_epas = await get_all_epa_aqis(database, None)
    all_json = convert_all_to_view_dict(all_reads, all_epas)
    return all_json


@app.get("/api/latest_data")
async def latest_data(
    database: databases.Database = Depends(get_database),
):
    """Retrieve most recent reads."""
    latest_reads = await get_latest_read(database)
    latest_epa = await get_latest_epa_aqi(database)
    return {
        "epa": latest_epa.epa_aqi,
        "level": aqi_common.get_epa_level(latest_epa.epa_aqi).name,
        "pm25": latest_reads.pm25,
        "pm10": latest_reads.pm10,
    }


@app.get("/api/status")
async def status():
    """Get the system status."""

    return {"status": "OK"}


class RegisterDevice(BaseModel):
    device_name: str


@app.post("/api/register")
async def register_device(
    device_details: RegisterDevice,
    database: databases.Database = Depends(get_database),
):
    device_id = await add_device(
        database,
        device_name=device_details.device_name,
        registration_timestamp=datetime.now()
    )
    return {"device_id": device_id}


class UpdateStatus(BaseModel):
    device_id: int
    status: str


@app.post("/api/status")
async def update_device_status(
    status: UpdateStatus,
    database: databases.Database = Depends(get_database),
):

    status_id = await get_status_id(database, status.status)
    if not status_id:
        raise Exception("No such status found %s".format(status.status))
    await add_device_status(database, datetime.now(), status.device_id, status_id)
    return {"device_id": status.device_id}


class UpdateError(BaseModel):
    device_id: int
    error_message: str


@app.post("/api/error")
async def report_device_error(error: UpdateError, database: databases.Database = Depends(get_database),):
    await add_device_error(database, datetime.now(), error.device_id, error.error_message)
    return {"device_id": error.device_id}


class AddRead(BaseModel):
    device_id: int
    pmtwofive: float | None = None
    pmten: float | None = None
    ground_level_ozone: float | None = None
    carbon_monoxide: float | None = None
    sulfur_dioxide: float | None = None
    nitrogen_dioxide: float | None = None


@app.post("/api/read")
async def report_device_read(read: AddRead, database: databases.Database = Depends(get_database)):
    await add_read(
        database,
        event_time=datetime.now(),
        device_id=read.device_id,
        pm10=read.pmten,
        pm25=read.pmtwofive,
        ground_level_ozone=read.ground_level_ozone,
        carbon_monoxide=read.carbon_monoxide,
        sulfur_dioxide=read.sulfur_dioxide,
        nitrogen_dioxide=read.nitrogen_dioxide,
    )
    return {"device_id": read.device_id}


def start():
    """Start the server."""
    env_config = get_config_from_env()
    uvicorn.run(app, host=env_config.server_host, port=env_config.server_port)


def debug():
    """Start the server in debug mode, with hotswapping code."""
    env_config = get_config_from_env()
    uvicorn.run("aqimon.server:app", host=env_config.server_host, port=env_config.server_port, reload=True)
