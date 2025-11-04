import asyncio
import json
import os
import traceback
import warnings
from collections import defaultdict
from datetime import datetime, timedelta
from io import BytesIO

import pandas as pd
from aiogoogle import Aiogoogle
from aiogoogle.auth.creds import ServiceAccountCreds
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaIoBaseUpload

from api.callture import download_recording
from api.errors import TransferException

"""
google_drive.py

This module provides utilities for anything Google Drive related
It allows the program to access and upload to Google Drive via its API

Functions:
    get_service
    upload_to_drive
    get_drive_folder
    create_folder_path
    create_folder
    setup_date_folders
    upload_df_to_drive
    transfer_file

Author: Terry Luan
Date: 2025-07-14
"""


# from api.callture import a_download_recording
from api.pandas_utility import PersonRow

service_account_file = "service_account.json"
scopes = [
    "https://www.googleapis.com/auth/drive.file",
    "https://www.googleapis.com/auth/drive.readonly",
]

service_account_key = json.load(open(service_account_file))
status_folder_cache: dict[tuple[str, str], str] = {}
status_folder_locks: dict[tuple[str, str], asyncio.Lock] = defaultdict(asyncio.Lock)
creds = ServiceAccountCreds(scopes=scopes, **service_account_key)


def get_service():
    credentials = service_account.Credentials.from_service_account_file(
        service_account_file, scopes=scopes
    )
    service = build("drive", "v3", credentials=credentials)
    return service


async def upload_to_drive(
    recording, object_bytes: bytes, root_id=os.environ.get("ROOT_FOLDER_ID")
):
    recording_id = recording.CDRID
    recording_status = recording.Status
    # For some reason, when downloading from the new interface, it does not include the extension number
    # name = "_".join(recording.Time.split()[::-1]) + "_" + str(recording.Line_No) + "_" + str(recording.Ext_No) + "_" + str(recording_id)
    name = (
        "_".join(recording.Time.split()[::-1])
        + "_"
        + str(recording.Line_No)
        + "_"
        + str(recording_id)
    )
    description = "\n".join(
        [
            f"{field}: {getattr(recording, field)}"
            for field in recording._fields[1:]
            if field not in ["Year", "Month", "Day"]
        ]
    )
    mime_type = "audio/mpeg"

    object_stream = BytesIO(object_bytes)

    try:
        async with Aiogoogle(service_account_creds=creds) as aiogoogle:
            service = await aiogoogle.discover("drive", "v3")

            # Finds folder of recording_status to put the file into
            folder = await aiogoogle.as_service_account(
                service.files.list(
                    q=f"name = '{recording_status}' and '{root_id}' in parents and trashed = false and mimeType = 'application/vnd.google-apps.folder'",
                    fields="files(id, name)",
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                )
            )
            if folder["files"]:
                status_folder_id = folder["files"][0]["id"]
            else:
                print(
                    f"Warning: Folder '{recording_status}' was not found in root so uploading file to root instead"
                )
                status_folder_id = root_id
            # Checks if the recording already exists in folder location
            find_dupe = await aiogoogle.as_service_account(
                service.files.list(
                    q=f"name = '{name}' and '{status_folder_id}' in parents and trashed = false",
                    spaces="drive",
                    fields="files(id, name)",
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                )
            )
            if find_dupe["files"]:
                print(f"File '{name}' already exists in drive. Skipping upload.")
                return
            print(f"Uploading {recording.CDRID} to {recording_status}")
            file_metadata = {
                "name": name,
                "parents": [status_folder_id],
                "description": description,
                "mimeType": mime_type,
            }
            await aiogoogle.as_service_account(
                service.files.create(
                    json=file_metadata,
                    pipe_from=object_stream,
                    fields="id",
                    supportsAllDrives=True,
                )
            )

    except HttpError as error:
        print(f"An error occurred uploading to drive: {error}")


def get_drive_folder(name=None, root_id=os.environ.get("ROOT_FOLDER_ID")):
    """
    Searches for all Google Drive folders matching the given name.

    Args:
        name (str): The name of the folder to search for.
        root_id (str, optional): The ID of the parent folder to search within.
            Defaults to the value of the "ROOT_FOLDER_ID" environment variable.

    Returns:
        List[dict[str, str]]: A list of folders matching the name, where each folder is represented
        as a dictionary with 'id' and 'name' keys.
    """
    try:
        service = get_service()

        query = f"name='{name}' and " if name else ""
        query += (
            f"mimeType='application/vnd.google-apps.folder' and "
            f"trashed = false and "
            f"'{root_id}' in parents"
        )

        results = (
            service.files()  # pylint: disable=maybe-no-member
            .list(
                q=query,
                driveId=os.environ.get("DRIVE_ID"),
                corpora="drive",
                fields="files(id, name)",
                includeItemsFromAllDrives=True,
                supportsAllDrives=True,
            )
            .execute()
        )

    except HttpError as error:
        print(f"An error occurred getting drive folder: {error}")

    return results["files"]


def create_folder_path(path: str, root_id=os.environ.get("ROOT_FOLDER_ID")):
    """
    Creates a folder path in Google Drive under the specified root folder.

    Args:
        path (str): The folder path to create (e.g., "Parent/Child/Subfolder").
        root_id (str, optional): The ID of the root folder under which the path will be created.
                                 Defaults to os.environ.get("ROOT_FOLDER_ID").

    Returns:
        dict[str, str]: A dictionary containing the 'id' and 'name' of the final folder in the path.
    """
    path_dir = path.split("/")

    current_parent_id = root_id
    folder = None
    for current_folder in path_dir:
        folder = create_folder(current_folder, current_parent_id)
        current_parent_id = folder.get("id")
    return folder


def create_folder(name, parent_id=os.environ.get("ROOT_FOLDER_ID")):
    """
    Creates a specific folder in Google Drive under the specified root folder.

    Args:
        name (str): The folder to create
        parent_id (str, optional): The id of the parent folder under which to create the folder.
                                   Defaults to os.environ.get("ROOT_FOLDER_ID").

    Returns:
        dict[str, str]: A dictionary containing the 'id' and 'name' of the folder created.
    """

    service = get_service()
    folder_metadata = {
        "name": name,
        "mimeType": "application/vnd.google-apps.folder",
        "parents": [parent_id],
    }

    try:
        file = (
            service.files()  # pylint: disable=no-member
            .create(body=folder_metadata, fields="id, name", supportsAllDrives=True)
            .execute()
        )
    except HttpError as error:
        print(f"An error occurred creating a folder: {error}")
        file = None
    return file


def setup_date_folders(
    date_range: str, root_folder_id=os.environ.get("ROOT_FOLDER_ID")
):
    """
    Checks if date folders are correctly set up for the given range, and creates them if not.

    The structure will be:
    - Root folder
      - Year folders (e.g., 2024)
        - Month folders (e.g., 01, 02, ...)
          - Day folders (e.g., 01, 02, ...)

    Args:
        date_range (str): A string describing the date range to check/create folders for.
                   Format: '%d %b %Y - %d %b %Y'
        root_folder_id (str, optional): ID of the parent folder under which to organize the structure.
                                      Defaults to os.environ.get("ROOT_FOLDER_ID").

    Returns:
        dict[str, dict[str, dict[str, str]]]: Nested dicts mapping [month][day][year] to folder ID.
        Example: result["01"]["12"]["2020"] returns the folder ID for Jan 12, 2020.
    """

    start_date, end_date = date_range.split(" - ")

    # A list of dictionaries which relate folders to ids
    # The dictionaries correspond to the year, month and day
    year_id_map = {}
    month_id_map: dict[str, dict[str, str]] = defaultdict(dict)
    day_id_map: dict[str, dict[str, dict[str, str]]] = defaultdict(
        lambda: defaultdict(dict)
    )

    date_format = "%d %b %Y"

    dt_start_date = datetime.strptime(start_date, date_format)
    dt_end_date = datetime.strptime(end_date, date_format)

    current_date = dt_start_date

    current_year, current_month = "", ""

    while current_date <= dt_end_date:
        if current_date.strftime("%Y") != current_year:
            current_year = current_date.strftime("%Y")
            folder = get_drive_folder(current_year, root_folder_id)
            if not folder:
                folder = create_folder(current_year, root_folder_id)
            elif len(folder) != 1:
                warnings.warn(
                    f"WARNING - Year: There are multiple folders under the parent folder {root_folder_id} with name {current_year}."
                )
            else:
                folder = folder[0]
            year_id_map[current_year] = folder["id"]

        year_folder_id = year_id_map[current_year]

        if current_date.strftime("%m") != current_month:
            current_month = current_date.strftime("%m")
            folder = get_drive_folder(current_month, year_folder_id)
            if not folder:
                folder = create_folder(current_month, year_folder_id)
            elif len(folder) != 1:
                warnings.warn(
                    f"WARNING - Month: There are multiple folders under the parent folder {year_folder_id} with name {current_month}."
                )
            else:
                folder = folder[0]
            month_id_map[current_year][current_month] = folder["id"]

        month_folder_id = month_id_map[current_year][current_month]

        current_day = current_date.strftime("%d")
        folder = get_drive_folder(current_day, month_folder_id)
        if not folder:
            folder = create_folder(current_day, month_folder_id)
        elif len(folder) != 1:
            warnings.warn(
                f"WARNING - Day: There are multiple folders under the parent folder {month_folder_id} with name {current_day}."
            )
        else:
            folder = folder[0]
        day_id_map[current_year][current_month][current_day] = folder["id"]
        current_date += timedelta(days=1)

    return day_id_map

async def get_or_create_status_folder(recording_status: str, parent_folder_id: str) -> str:
    key = (parent_folder_id, recording_status)
    if key in status_folder_cache:
        return status_folder_cache[key]
    async with status_folder_locks[key]:
        if key in status_folder_cache:
            return status_folder_cache[key]

        folders = await asyncio.to_thread(get_drive_folder, recording_status, parent_folder_id)
        if not folders:
            folder = await asyncio.to_thread(create_folder, recording_status, parent_folder_id)
        elif len(folders) != 1:
            warnings.warn(
                f"WARNING - Multiple folders for status '{recording_status}' under folder ID {parent_folder_id}"
            )
            folder = folders[0]
        else:
            folder = folders[0]

        status_folder_cache[key] = folder["id"]
        return folder["id"]


def upload_df_to_drive(
    df: pd.DataFrame,
    day_id_map: dict[str, dict[str, dict[str, str]]],
):
    asyncio.run(_upload_df_async(df, day_id_map))


async def _upload_df_async(
    df: pd.DataFrame,
    day_id_map: dict[str, dict[str, dict[str, str]]],
):
    callture_semaphore = asyncio.Semaphore(
        int(os.environ.get("CALLTURE_DOWNLOAD_LIMIT", 30))
    )
    google_semaphore = asyncio.Semaphore(
        int(os.environ.get("GOOGLE_UPLOAD_LIMIT", 100))
    )

    print("Starting to Upload Async")

    task_states: list[TransferException | None] = await asyncio.gather(
        *(
            transfer_file(
                recording,
                day_id_map[recording.Year][recording.Month][recording.Day],
                callture_semaphore,
                google_semaphore,
            )
            for recording in df.itertuples()
        ),
        return_exceptions=True,
    )
    errors: list[TransferException] = [e for e in task_states if e]
    if errors:
        print("The following errors occured")
        for e in errors:
            print(e)
        raise TransferException(
            f"File Transfer Error: file(s) with id's: {[e.recording_id for e in errors]} could not be transferred. Please refer to logs for more details"
        )


async def transfer_file(
    recording: PersonRow,
    day_folder_id: str,
    callture_semaphore: asyncio.Semaphore,
    google_semaphore: asyncio.Semaphore,
):
    try:
        recording_status = recording.Status
        status_folder_id = await get_or_create_status_folder(recording_status, day_folder_id)

        async with callture_semaphore:
            req = await download_recording(recording)
        async with google_semaphore:
            await upload_to_drive(recording, req.content, status_folder_id)
    except Exception as e:
        raise TransferException(traceback.format_exc(), recording.CDRID) from e
