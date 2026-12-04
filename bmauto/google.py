import hashlib
import io
import re
from urllib.parse import quote

import google.auth
import httpx
from docx import Document
from google.auth.transport.requests import Request

from .core import (DEFAULT_COLUMNS, append_materials, assignment_from_task, table_layout, assignment_index,
                   schedule_field_names, plan_columns, row_content, column_letter, parse_date, parse_time)
from .statuses import APPROVED, PLANNED, PLAN_READY, StatusSheets, status_day

SCOPES = ["https://www.googleapis.com/auth/drive", "https://www.googleapis.com/auth/spreadsheets"]


class Google(StatusSheets):
    def __init__(self, credentials_file):
        self.credentials_file = credentials_file
        self.credentials = None
        self.http = httpx.Client(timeout=90)

    def request(self, method, path, **kwargs):
        if self.credentials is None:
            from pathlib import Path
            if not Path(self.credentials_file).is_file():
                raise ValueError("Google ещё не подключён. Откройте настройки проекта и подключите Google")
            self.credentials, _ = google.auth.load_credentials_from_file(self.credentials_file, scopes=SCOPES)
        if not self.credentials.valid:
            self.credentials.refresh(Request())
        url = ("https://sheets.googleapis.com/" + path.removeprefix("sheets/")
               if path.startswith("sheets/") else "https://www.googleapis.com/" + path)
        headers = {**kwargs.pop("headers", {}), "Authorization": f"Bearer {self.credentials.token}"}
        response = self.http.request(method, url, headers=headers, **kwargs)
        response.raise_for_status()
        return response.json() if response.content else {}

    def rows(self, project):
        if "_sheet_id" in project:
            grid = {"sheetId": project["_sheet_id"]}
            rows = self.values_by_grid(project, grid, "FORMATTED_VALUE")
            return self.expand_plan_dates(project, grid, rows)
        sheet = "'" + project["worksheet"].replace("'", "''") + "'"
        return self.request("GET", f"sheets/v4/spreadsheets/{project['spreadsheet_id']}/values/{quote(sheet, safe='')}").get("values", [])

    def values_by_grid(self, project, grid, render):
        body = {"dataFilters": [{"gridRange": grid}], "valueRenderOption": render}
        result = self.request("POST", f"sheets/v4/spreadsheets/{project['spreadsheet_id']}/values:batchGetByDataFilter", json=body)
        ranges = result.get("valueRanges", [])
        return ranges[0].get("valueRange", {}).get("values", []) if ranges else []

    def expand_plan_dates(self, project, grid, rows):
        try:
            header, headers = table_layout(rows, project)
        except ValueError:
            return rows
        columns = plan_columns(headers)
        if not columns:
            return rows
        column = columns["дата"]
        abbreviated = [index for index in range(header, len(rows)) if column < len(rows[index])
                       and re.fullmatch(r"\d{1,2}\.\d{1,2}\.?", str(rows[index][column]).strip())]
        if not abbreviated:
            return rows
        raw_dates = self.values_by_grid(project, {
            **grid, "startColumnIndex": column, "endColumnIndex": column + 1,
            "startRowIndex": header, "endRowIndex": len(rows),
        }, "UNFORMATTED_VALUE")
        for index in abbreviated:
            offset = index - header
            raw = raw_dates[offset][0] if offset < len(raw_dates) and raw_dates[offset] else None
            if type(raw) in (int, float):
                day = status_day(raw)
                shown = tuple(map(int, str(rows[index][column]).strip().strip(".").split(".")))
                if shown == (day.day, day.month):
                    rows[index][column] = day.isoformat()
        return rows

    def set_link(self, project, row, headers, url):
        project = {**DEFAULT_COLUMNS, **project}
        rows = self.rows(project)
        header_row, current_headers = table_layout(rows, project)
        index = assignment_index(current_headers, project)
        if row <= header_row or row > len(rows) or len(current_headers) <= index:
            raise ValueError("Строка задания изменилась. Откройте дату заново")
        values = rows[row - 1]
        fields = dict(zip(current_headers, list(values) + [""] * len(current_headers)))
        expected = project.get("_expected_fields", {})
        for key in schedule_field_names(project, current_headers):
            if "_expected_fields" in project and fields.get(key, "") != expected.get(key, ""):
                raise ValueError("Дата или площадка задания изменилась во время отправки. Откройте дату заново")
        description, existing = row_content(values, current_headers, project)
        if "_expected_assignment" in project and description != project["_expected_assignment"]:
            raise ValueError("Задание в таблице изменилось во время отправки. Откройте дату заново")
        if columns := plan_columns(current_headers):
            index = columns["готовая публикация"]
            original = existing or ""
            if original and original != url:
                raise ValueError("У задания уже есть другая ссылка; перезапись запрещена")
            updated = url
        else:
            original = str(values[index]) if len(values) > index else ""
            updated = append_materials(original, url)
        if updated == original:
            return
        if "_sheet_id" in project:
            self.request("POST", f"sheets/v4/spreadsheets/{project['spreadsheet_id']}:batchUpdate", json={"requests": [{"updateCells": {
                "range": {"sheetId": project["_sheet_id"], "startRowIndex": row - 1, "endRowIndex": row,
                          "startColumnIndex": index, "endColumnIndex": index + 1},
                "rows": [{"values": [{"userEnteredValue": {"stringValue": updated}}]}], "fields": "userEnteredValue"}}]})
            return
        sheet = "'" + project["worksheet"].replace("'", "''") + "'"
        cell = quote(f"{sheet}!{column_letter(index + 1)}{row}", safe="")
        self.request("PUT", f"sheets/v4/spreadsheets/{project['spreadsheet_id']}/values/{cell}",
                     params={"valueInputOption": "RAW"}, json={"values": [[updated]]})

    def worksheets(self, project):
        result = self.request("GET", f"sheets/v4/spreadsheets/{project['spreadsheet_id']}", params={"fields": "sheets(properties(sheetId,title))"})
        return [sheet["properties"] for sheet in result.get("sheets", [])]

    def write_plan_statistics(self, project, source, metrics):
        sheet_id = source["sheet_id"]
        rows = self.rows({**project, "_sheet_id": sheet_id})
        header, headers = table_layout(rows, project)
        columns = plan_columns(headers)
        if not columns or "время" not in columns:
            return False
        matching = []
        for index, row in enumerate(rows[header:], header):
            cells = list(row) + [""] * len(headers)
            if (cells[columns["готовая публикация"]] != source["url"]
                    or cells[columns["тема"]] != source["topic"]
                    or cells[columns["площадка"]] != source["platform"]):
                continue
            try:
                date_matches = parse_date(str(cells[columns["дата"]])).isoformat() == source["day"]
                time_matches = parse_time(cells[columns["время"]]) == parse_time(source["time"])
            except ValueError:
                continue
            if date_matches and time_matches:
                matching.append((index, cells))
        if len(matching) != 1:
            return False
        row, cells = matching[0]
        requests = []

        def set_cell(index, col, value):
            return {"updateCells": {"start": {"sheetId": sheet_id, "rowIndex": index, "columnIndex": col},
                                    "rows": [{"values": [{"userEnteredValue": value}]}],
                                    "fields": "userEnteredValue"}}

        missing = [label for label in metrics if label.casefold() not in columns]
        if missing:
            if any(any(cells[len(headers):]) for cells in rows):
                return False
            metadata = self.request("GET", f"sheets/v4/spreadsheets/{source['book']}",
                                    params={"fields": "sheets(properties(sheetId,gridProperties(columnCount)))"})
            grid = next((sheet["properties"]["gridProperties"]["columnCount"] for sheet in metadata["sheets"]
                         if sheet["properties"]["sheetId"] == sheet_id), None)
            if grid is None:
                return False
            extra = len(headers) + len(missing) - grid
            if extra > 0:
                requests.append({"appendDimension": {"sheetId": sheet_id, "dimension": "COLUMNS", "length": extra}})
            for col, label in enumerate(missing, len(headers)):
                columns[label.casefold()] = col
                requests.append(set_cell(header - 1, col, {"stringValue": label}))
        for label, value in metrics.items():
            col = columns[label.casefold()]
            if value is not None and (col >= len(cells) or str(cells[col]) != str(value)):
                requests.append(set_cell(row, col, {"numberValue": value}))
        if requests:
            self.request("POST", f"sheets/v4/spreadsheets/{source['book']}:batchUpdate", json={"requests": requests})
        return True

    def new_id(self):
        return self.request("GET", "drive/v3/files/generateIds", params={"count": 1})["ids"][0]

    def exists(self, file_id):
        try:
            self.request("GET", f"drive/v3/files/{file_id}", params={"fields": "id", "supportsAllDrives": "true"})
            return True
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                return False
            raise

    def folder(self, file_id, parent, name, properties=None):
        if not self.exists(file_id):
            metadata = {"id": file_id, "name": name, "parents": [parent], "mimeType": "application/vnd.google-apps.folder"}
            if properties:
                metadata["appProperties"] = properties
            self.request("POST", "drive/v3/files", params={"supportsAllDrives": "true"},
                         json=metadata)

    def project_folder(self, store, project):
        if not hasattr(self, "_drive_account"):
            self._drive_account = self.request("GET", "drive/v3/about", params={"fields": "user(permissionId)"}).get("user", {}).get("permissionId")
        if not self._drive_account:
            raise ValueError("Не удалось определить аккаунт Google Диска. Подключите Google заново")
        root = self.managed_folder(store, self._drive_account, "root", "BMauto", "BMauto")
        return self.managed_folder(store, self._drive_account, root, "project:" + project["id"], project["name"],
                                   {"bmautoProject": project["id"]})

    def managed_folder(self, store, account, parent, location, name, properties=None):
        cached = store.drive_location(account, parent, location)
        if cached and not cached["ready"]:
            self.folder(cached["id"], parent, name, properties)
            store.save_drive_location(account, parent, location, cached["id"], ready=True)
            return cached["id"]
        if cached:
            try:
                info = self.request("GET", f"drive/v3/files/{cached['id']}", params={"fields": "id,name,parents,trashed"})
                if not info.get("trashed") and info.get("name") == name and (parent == "root" or parent in info.get("parents", [])):
                    return cached["id"]
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code != 404:
                    raise
        def escape(value):
            return str(value).replace("\\", "\\\\").replace("'", "\\'")
        query = f"trashed=false and mimeType='application/vnd.google-apps.folder' and '{escape(parent)}' in parents and name='{escape(name)}'"
        for key, value in (properties or {}).items():
            query += f" and appProperties has {{ key='{escape(key)}' and value='{escape(value)}' }}"
        found = self.request("GET", "drive/v3/files", params={"q": query, "fields": "files(id)", "pageSize": 1, "orderBy": "createdTime"}).get("files", [])
        if found:
            file_id = found[0]["id"]
            store.save_drive_location(account, parent, location, file_id, ready=True)
            return file_id
        file_id = self.new_id()
        store.save_drive_location(account, parent, location, file_id)
        self.folder(file_id, parent, name, properties)
        store.save_drive_location(account, parent, location, file_id, ready=True)
        return file_id

    def upload(self, file_id, parent, name, content, mime):
        if self.exists(file_id):
            return
        # Create metadata with a preallocated ID, then upload bytes. An interrupted upload
        # is resumed by checking size rather than treating metadata as completion.
        self.request("POST", "drive/v3/files", params={"supportsAllDrives": "true"},
                     json={"id": file_id, "name": name, "parents": [parent], "mimeType": mime})
        self.upload_content(file_id, content, mime)

    def upload_content(self, file_id, content, mime):
        self.request("PATCH", f"upload/drive/v3/files/{file_id}",
                     params={"uploadType": "media", "supportsAllDrives": "true"}, content=content, headers={"Content-Type": mime})

    def trash(self, file_id):
        try:
            self.request("PATCH", f"drive/v3/files/{file_id}", params={"supportsAllDrives": "true"}, json={"trashed": True})
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise

    def share(self, folder):
        permissions = self.request("GET", f"drive/v3/files/{folder}/permissions",
                                   params={"supportsAllDrives": "true"}).get("permissions", [])
        if not any(p["type"] == "anyone" and p["role"] == "reader" for p in permissions):
            self.request("POST", f"drive/v3/files/{folder}/permissions",
                         params={"supportsAllDrives": "true"}, json={"type": "anyone", "role": "reader"})


def word_document(text):
    document = Document()
    for line in text.splitlines():
        document.add_paragraph(line)
    output = io.BytesIO()
    document.save(output)
    return output.getvalue()


def publish(google, store, key, project, task):
    project = {**DEFAULT_COLUMNS, **project}
    draft = store.draft(key)
    if not draft["text"].strip() and not draft["photos"]:
        raise ValueError("Сначала сохраните текст или хотя бы одно фото")
    if len(draft["photos"]) > 9:
        raise ValueError("Можно отправить не более 9 фотографий")
    if task.get("source_spreadsheet_id", project["spreadsheet_id"]) != project["spreadsheet_id"]:
        raise ValueError("Таблица проекта изменилась. Откройте задание заново")
    project = {**project, "worksheet": task.get("worksheet", project.get("worksheet", "Авто"))}
    if "sheet_id" in task:
        project["_sheet_id"] = task["sheet_id"]
    rows = google.rows(project)
    if not rows:
        raise ValueError("Исходная вкладка задания пуста. Откройте список дат заново")
    header_row, headers = table_layout(rows, project)
    index = assignment_index(headers, project)
    project["_expected_fields"] = task["fields"]
    project["_expected_assignment"] = assignment_from_task(task)
    row = task["row"]
    if row <= header_row or row > len(rows) or len(headers) <= index:
        raise ValueError("Строка задания изменилась. Откройте дату заново")
    current = dict(zip(headers, rows[row - 1] + [""] * len(headers)))
    expected = task["fields"]
    current_description, existing = row_content(rows[row - 1], headers, project)
    if (current_description != project["_expected_assignment"] or
        any(current.get(key, "") != expected.get(key, "") for key in schedule_field_names(project, headers))):
        raise ValueError("Задание в таблице изменилось. Откройте список дат заново")
    url = f"https://drive.google.com/drive/folders/{draft['folder']}" if draft["folder"] else None
    if existing and existing != url:
        raise ValueError("У задания уже есть другая ссылка; перезапись запрещена")
    if draft["published"] and not draft.get("dirty"):
        google.share(draft["folder"])
        google.set_link(project, row, headers, url)
        columns = plan_columns(headers)
        approved = (current.get(headers[columns["статус"]]) == PLAN_READY if columns
                    else str(rows[row - 1][0]) == APPROVED)
        google.set_status(project, task, APPROVED if approved else PLANNED, url)
        return url
    if not draft["folder"] or not google.exists(draft["folder"]):
        draft["parent"] = draft.get("parent") or google.project_folder(store, project)
        draft["folder"] = draft["folder"] or google.new_id()
        store.save_draft(key, draft)
        google.folder(draft["folder"], draft["parent"], task["day"])
    files = []
    if draft["text"].strip():
        files.append(("publication.docx", word_document(draft["text"]),
                      "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                      hashlib.sha256(draft["text"].encode()).hexdigest()))
    for i, photo in enumerate(draft["photos"], 1):
        content = (store.root / photo["path"]).read_bytes()
        files.append((f"photo_{i:02}.{photo.get('extension', 'jpg')}", content, photo.get("mime", "image/jpeg"), hashlib.sha256(content).hexdigest()))
    for name, content, mime, fingerprint in files:
        entry = draft["uploads"].get(name)
        if entry is None:
            entry = {"id": google.new_id(), "done": False}
            draft["uploads"][name] = entry
            store.save_draft(key, draft)
        if not entry["done"] or entry.get("fingerprint") != fingerprint:
            if google.exists(entry["id"]):
                google.upload_content(entry["id"], content, mime)
            else:
                google.upload(entry["id"], draft["folder"], name, content, mime)
            entry["done"] = True
            entry["fingerprint"] = fingerprint
            store.save_draft(key, draft)
    # Remove only files previously created for this draft. Other folder contents stay intact.
    for name in set(draft["uploads"]) - {item[0] for item in files}:
        google.trash(draft["uploads"][name]["id"])
        del draft["uploads"][name]
        store.save_draft(key, draft)
    google.share(draft["folder"])
    url = f"https://drive.google.com/drive/folders/{draft['folder']}"
    google.set_link(project, row, headers, url)
    google.set_status(project, task, PLANNED, url)
    draft["published"] = True
    draft["dirty"] = False
    draft["approved"] = False
    store.save_draft(key, draft)
    return url
