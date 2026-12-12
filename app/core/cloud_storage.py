import base64
import binascii
import json
import re
from os import urandom
from time import monotonic
from urllib.parse import urlsplit
from uuid import uuid4

from cryptography.hazmat.primitives.ciphers.aead import AESGCM


MAGIC = b"PGS1"
DRIVE = "https://www.googleapis.com/drive/v3/files"
DRIVE_UPLOAD = "https://www.googleapis.com/upload/drive/v3/files"


def snapshot_key(value):
    try:
        key = base64.b64decode(value, altchars=b"-_", validate=True)
    except binascii.Error:
        key = b""
    if len(key) != 32:
        raise ValueError("GROUP_BACKUP_KEY должен содержать 32 байта в Base64.")
    return key


def seal(key, group_id, payload):
    header = MAGIC + group_id.to_bytes(8, "big")
    nonce = urandom(12)
    return header + nonce + AESGCM(key).encrypt(nonce, payload, header)


def unseal(key, payload):
    if len(payload) < 40 or payload[:4] != MAGIC:
        raise ValueError("Неизвестный формат снимка группы.")
    return AESGCM(key).decrypt(payload[12:24], payload[24:], payload[:12])


class DriveStore:
    name = "drive"

    def __init__(self, folder, client_id, secret, refresh, client):
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,180}", folder) or folder == "root":
            raise ValueError("Укажите ID отдельной закрытой папки Google Drive.")
        self.folder = folder
        self.auth = {"client_id": client_id, "client_secret": secret,
                     "refresh_token": refresh, "grant_type": "refresh_token"}
        self.client = client
        self.token = ""
        self.until = 0.0
        self.folders = {}

    async def headers(self):
        if not self.token or monotonic() >= self.until:
            response = await self.client.post("https://oauth2.googleapis.com/token", data=self.auth, timeout=12)
            response.raise_for_status()
            payload = response.json()
            self.token = payload["access_token"]
            self.until = monotonic() + max(0, int(payload["expires_in"]) - 60)
        return {"Authorization": f"Bearer {self.token}"}

    async def request(self, method, url, *, params=None, headers=None, **options):
        merged = (await self.headers()) | (headers or {})
        response = await self.client.request(method, url, headers=merged, params=params, timeout=20, **options)
        if response.status_code == 401:
            self.token = ""
        response.raise_for_status()
        return response.json() if response.content else {}

    async def find(self, parent, name, mime):
        conditions = f"'{parent}' in parents and name = '{name}' and mimeType = '{mime}' and trashed = false"
        result = await self.request("GET", DRIVE, params={"q": conditions, "fields": "files(id),nextPageToken",
                                    "pageSize": 2, "supportsAllDrives": "true", "includeItemsFromAllDrives": "true"})
        files = result["files"]
        if len(files) > 1 or result.get("nextPageToken"):
            raise ValueError("В Google Drive есть несколько файлов или папок снимка с одинаковым именем.")
        identifier = files[0]["id"] if files else None
        if identifier and not re.fullmatch(r"[A-Za-z0-9_-]{1,180}", identifier):
            raise ValueError("Некорректный ID Google Drive.")
        return identifier

    async def verify_folder(self):
        result = await self.request("GET", f"{DRIVE}/{self.folder}",
                                    params={"fields": "mimeType,trashed,capabilities(canAddChildren)",
                                            "supportsAllDrives": "true"})
        if (result.get("mimeType") != "application/vnd.google-apps.folder" or result.get("trashed") or
                not result.get("capabilities", {}).get("canAddChildren")):
            raise ValueError("Google-аккаунту нужен доступ на запись в указанную папку.")

    async def group_folder(self, group_id):
        folder_name = f"group-{group_id}"
        folder = self.folders.get(group_id)
        if not folder:
            mime = "application/vnd.google-apps.folder"
            folder = await self.find(self.folder, folder_name, mime)
            if not folder:
                result = await self.request("POST", DRIVE, params={"supportsAllDrives": "true"},
                                            json={"name": folder_name, "parents": [self.folder], "mimeType": mime})
                folder = result["id"]
                if not re.fullmatch(r"[A-Za-z0-9_-]{1,180}", folder):
                    raise ValueError("Некорректный ID Google Drive.")
            self.folders[group_id] = folder
        return folder

    async def put(self, group_id, data, name="snapshot.enc"):
        folder = await self.group_folder(group_id)
        mime = "application/octet-stream"
        file_id = await self.find(folder, name, mime)
        try:
            if len(data) > 5_000_000:
                await self.resumable(folder, name, mime, file_id, data)
                return
            if file_id:
                await self.request("PATCH", f"{DRIVE_UPLOAD}/{file_id}", headers={"Content-Type": mime},
                                   params={"uploadType": "media", "supportsAllDrives": "true"}, content=data)
                return
            boundary = uuid4().hex
            metadata = json.dumps({"name": name, "parents": [folder], "mimeType": mime}).encode()
            body = (f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n".encode() + metadata +
                    f"\r\n--{boundary}\r\nContent-Type: {mime}\r\n\r\n".encode() + data +
                    f"\r\n--{boundary}--\r\n".encode())
            await self.request("POST", DRIVE_UPLOAD, headers={"Content-Type": f"multipart/related; boundary={boundary}"},
                               params={"uploadType": "multipart", "supportsAllDrives": "true"}, content=body)
        except Exception:
            self.folders.pop(group_id, None)
            raise

    async def resumable(self, folder, name, mime, file_id, data):
        url = f"{DRIVE_UPLOAD}/{file_id}" if file_id else DRIVE_UPLOAD
        method = "PATCH" if file_id else "POST"
        metadata = {} if file_id else {"name": name, "parents": [folder], "mimeType": mime}
        headers = (await self.headers()) | {"X-Upload-Content-Type": mime, "X-Upload-Content-Length": str(len(data))}
        response = await self.client.request(method, url, headers=headers, json=metadata, timeout=20,
                                             params={"uploadType": "resumable", "supportsAllDrives": "true"})
        response.raise_for_status()
        location = response.headers["Location"]
        upload = urlsplit(location)
        if upload.scheme != "https" or upload.netloc != "www.googleapis.com" or not upload.path.startswith("/upload/drive/"):
            raise ValueError("Google Drive вернул неожиданный адрес загрузки.")
        final = await self.client.put(location, content=data, headers={"Content-Type": mime}, timeout=90)
        final.raise_for_status()

    async def discard(self, group_id, name):
        folder = await self.group_folder(group_id)
        file_id = await self.find(folder, name, "application/octet-stream")
        if file_id:
            await self.request("PATCH", f"{DRIVE}/{file_id}", json={"trashed": True},
                               params={"supportsAllDrives": "true"})
