import hashlib
import json
import os
import time
from datetime import datetime
from pathlib import Path
from threading import Thread
from zoneinfo import ZoneInfo

import httpx
from dotenv import load_dotenv
from google.auth.exceptions import RefreshError

from .core import DEFAULT_COLUMNS, Store, assignment_from_task, plan_columns, plan_field, task_context
from .calendar import load_tasks
from .google import publish
from .llm import GenAPI
from .members import MemberMenus
from .oauth import GoogleMenus, ProjectGoogle
from .oauth_server import connections_from_env
from .projects import ProjectMenus
from .vk import VK, back_footer, photo_format, photo_identity, photo_size
from .statuses import APPROVED, COLORS, PLANNED, PUBLISHED, PLAN_READY, PLAN_REVIEW, PLAN_CHANGES, StatusSheets
from .postmypost import PostmypostScheduler
from .postmypost_menus import PostmypostMenus, SCREENS as PMP_SCREENS
from .statistics import statistics_loop

DATE_PAGE_SIZE = 8
DATE_COLUMN_SIZE = 4


class Bot:
    def __init__(self, config, store, vk, google, llm, allowed, connections=None, scheduler=None):
        store.seed_projects(config.get("projects", []))
        store.remove_demo()
        store.ensure_owners(min(allowed) if allowed else None)
        store.index_legacy_drafts()
        self.scheduler = scheduler or PostmypostScheduler(store, admins=allowed)
        self.postmypost_menus = PostmypostMenus(store, vk, allowed, self.scheduler)
        self.project_menus = ProjectMenus(store, vk, allowed, self.open_project, connections)
        self.member_menus = MemberMenus(store, vk, allowed)
        self.google_menus = GoogleMenus(connections, store, vk, allowed)
        self.zone = ZoneInfo("Europe/Moscow")
        self.store, self.vk, self.google, self.llm, self.allowed = store, vk, google, llm, allowed
        if hasattr(vk, "bind_store"):
            vk.bind_store(store)
        self._status_day = None
        self._status_retry_at = 0

    def refresh_statuses(self):
        today = datetime.now(self.zone).date()
        if self._status_day == today or time.monotonic() < self._status_retry_at:
            return
        self._status_retry_at = time.monotonic() + 300
        complete = True
        for project in self.store.projects().values():
            if not project.get("spreadsheet_id"):
                continue
            if isinstance(self.google, ProjectGoogle) and not self.google.connections.connected(project):
                continue
            try:
                google = self.google_for(project)
                google.sync_statuses(project, google.worksheets(project), today=today)
            except Exception:
                complete = False
                print("Не удалось обновить статусы проекта. Повтор через 5 минут.", flush=True)
        if complete:
            self._status_day = today

    def google_for(self, project):
        return self.google.for_project(project) if isinstance(self.google, ProjectGoogle) else self.google

    def open_project(self, user, project):
        if not self.store.can_access(project["id"], user, self.allowed):
            raise ValueError("Нет доступа к проекту")
        session = self.store.session(user)
        for key in ("wizard", "task", "member_input", "member_remove", "dates_error", "delete_confirmation"):
            session.pop(key, None)
        session.update(project=project["id"], view="dates", mode=None, page=0,
                       project_revision=project.get("revision", 1), tasks=[])
        if not project.get("spreadsheet_id"):
            session["dates_error"] = "Укажите Google Таблицу в настройках проекта, чтобы появились даты"
        else:
            try:
                tasks, warnings = load_tasks(self.google_for(project), project, datetime.now(self.zone).date())
                session["tasks"] = tasks
                if warnings:
                    session["dates_error"] = "\n".join(warnings)
            except ValueError as exc:
                session["dates_error"] = str(exc)
            except RefreshError:
                session["dates_error"] = "Google отклонил обновление доступа. Переподключите аккаунт через «Настройки» → «Подключить Google»"
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code
                session["dates_error"] = {
                    401: "Google отклонил подключение. Переподключите аккаунт через «Настройки» → «Подключить Google»",
                    403: "Google не разрешил боту прочитать таблицу. Проверьте доступ у подключённого аккаунта и разрешения Google Таблиц",
                    404: "Google не нашёл таблицу. Проверьте ссылку и доступ у подключённого аккаунта",
                }.get(status, f"Google Таблицы вернули ошибку HTTP {status}. Проверьте ссылку в настройках проекта")
            except Exception:
                session["dates_error"] = "Не удалось загрузить даты. Проверьте подключение Google и доступ к таблице в настройках проекта"
        self.store.save_session(user, session)
        self.show_dates(user, session)

    def draft_for(self, session, project):
        return self.store.task_draft(project, session['task'])

    def task_display(self, task):
        message = task_context(task)
        if task.get("material_url"):
            message += "\n\nГотовые материалы:\n" + task["material_url"]
        if task.get("status") and (task["status"] in COLORS or task["status"] in (PLAN_READY, PLAN_REVIEW, PLAN_CHANGES)):
            message += "\n\nСтатус: " + task["status"]
        return message

    def missing_generation_settings(self, project):
        return [label for key, label in (("concept", "Концепция"), ("prompt", "Промпт")) if not str(project.get(key) or "").strip()]

    def generation_setup_message(self, project, user):
        missing = ", ".join(self.missing_generation_settings(project))
        action = "Заполните их в настройках проекта" if self.store.can_manage(project["id"], user, self.allowed) else "Попросите владельца заполнить их в настройках проекта"
        return f"Для генерации не заполнены: {missing}. {action}"

    def task_buttons(self, session, project):
        _, draft = self.draft_for(session, project)
        navigation = [back_footer({"a": "task_home"})]
        send_button = None
        if (draft["text"].strip() or draft["photos"]) and (draft.get("dirty") or not draft["published"] or session["task"].get("material_url") != f"https://drive.google.com/drive/folders/{draft['folder']}"):
            send_button = ("Отправить в таблицу", {"a": "publish", "_color": "positive"})
        if session.get("mode") == "supplement":
            return [back_footer({"a": "task_home"}, ("Без дополнений", {"a": "no_supplement", "_color": "positive"}))]
        if session.get("mode") == "text":
            return navigation
        if session.get("mode") == "photos":
            remove = [(f"Удалить фото {i}", {"a": "remove_photo", "id": photo["id"]}) for i, photo in enumerate(draft["photos"], 1)]
            rows = [remove[i:i + 3] for i in range(0, len(remove), 3)]
            clear = ("Удалить все фото", {"a": "clear_photos", "_color": "negative"}) if remove else None
            return rows + [back_footer({"a": "task_home"}, clear)]
        buttons = []
        if draft["text"] or draft["photos"]:
            buttons.append(("Посмотреть черновик", {"a": "preview"}))
        buttons.append([("Редактировать текст" if draft["text"] else "Написать текст", {"a": "edit_text"}),
                        ("Сгенерировать заново" if draft["text"] else "Сгенерировать текст", {"a": "generate"})])
        buttons.append((f"Фотографии · {len(draft['photos'])}/9", {"a": "photos"}))
        schedule_current = draft.get("postmypost_id") and draft.get("approved_schedule") == self.scheduler.signature(project, session["task"])
        approval_status = PLAN_READY if plan_columns(session["task"]["fields"]) else APPROVED
        if not send_button and session["task"].get("material_url") and not draft.get("dirty") and (not schedule_current or session["task"].get("status") != approval_status):
            send_button = ("Согласовано", {"a": "approve", "_color": "positive"})
        return buttons + [back_footer({"a": "project_home"}, send_button)]

    def render(self, user, session=None, notice=None):
        session = self.store.session(user) if session is None else session
        if notice:
            self.vk.send(user, notice)
        if session.get("view") in {"pmp_personal", "pmp_token"}:
            if not self.store.can_enter(user, self.allowed):
                self.vk.send(user, "У вас нет доступных проектов. Попросите добавить вас в проект", [])
                return
            self.postmypost_menus.render(user, session)
            return
        if session.get("view") == "monitor":
            self.project_menus.show_monitor(user)
            return
        if user in self.allowed and session.get("view") == "project_admin_add":
            self.project_menus.ask_project_admin(user)
            return
        if user in self.allowed and session.get("view") == "project_admins":
            self.project_menus.show_project_admins(user, session.get("admins_page", 0))
            return
        if session.get("view") == "monitor_rotate" and session.get("monitor_confirmation"):
            self.project_menus.show_monitor_rotation(user, session["monitor_confirmation"])
            return
        project = self.store.projects().get(session.get("project"))
        if project and not self.store.can_access(project["id"], user, self.allowed):
            session = {"last_message": session.get("last_message", -1), "view": "projects"}
            self.store.save_session(user, session)
            project = None
        wizard = session.get("wizard")
        if wizard and ((wizard["kind"] == "create" and not self.store.can_create_project(user, self.allowed)) or (wizard["kind"] != "create" and not self.project_menus.can_edit(user, wizard["project"], wizard.get("field")))):
            session.pop("wizard", None)
            session["view"] = "home" if project else "projects"
            self.store.save_session(user, session)
        if project and session.get("view") == "project_delete" and session.get("delete_confirmation"):
            if self.store.can_manage(project["id"], user, self.allowed):
                self.project_menus.show_delete(user, project, session["delete_confirmation"])
            else:
                session.pop("delete_confirmation", None)
                self.store.save_session(user, session)
                self.project_menus.show_home(user, project)
            return
        if session.get("view") in {"members", "member_add", "member_remove"} and project:
            if self.store.can_manage(project["id"], user, self.allowed):
                if session.get("member_input"):
                    self.member_menus.ask(user)
                else:
                    self.member_menus.show(user, project, session.get("members_page", 0))
            else:
                self.project_menus.show_home(user, project)
            return
        if project and not self.store.can_manage(project["id"], user, self.allowed) and ("wizard" in session or session.get("view") in {"edit", "create"}) and not self.project_menus.can_edit(user, project["id"], (session.get("wizard") or {}).get("field")):
            session.pop("wizard", None)
            self.store.save_session(user, session)
            self.project_menus.show_home(user, project)
            return
        if project and session.get("view") in {"task", "supplement", "photos", "text", "dates"} and session.get("project_revision") != project.get("revision", 1):
            for key in ("tasks", "task", "mode"):
                session.pop(key, None)
            self.store.save_session(user, session)
            self.project_menus.show_home(user, project)
            return
        if project and session.get("view") in PMP_SCREENS:
            if self.store.can_manage(project["id"], user, self.allowed):
                self.postmypost_menus.render(user, session)
            else:
                self.project_menus.show_settings(user, project)
        elif "wizard" in session:
            self.project_menus.ask(user, session["wizard"])
        elif not project or session.get("view") == "projects":
            self.project_menus.show_projects(user)
        elif session.get("view") == "project_monitor":
            self.project_menus.show_project_monitor(user, project)
        elif session.get("view") == "project_monitor_rotate" and session.get("project_monitor_confirmation"):
            self.project_menus.show_project_monitor_rotation(user, project, session["project_monitor_confirmation"])
        elif session.get("view") == "settings":
            self.project_menus.show_settings(user, project, session.get("settings_page", 0))
        elif "task" in session and session.get("view") in {"task", "supplement", "photos", "text"}:
            self.vk.send(user, "Выберите действие для задания", self.task_buttons(session, project))
        elif session.get("view") == "dates" and "tasks" in session:
            self.show_dates(user, session)
        else:
            self.project_menus.show_home(user, project)

    def handle(self, message):
        user, peer = message["from_id"], message["peer_id"]
        if peer != user or user <= 0:
            return
        if not self.store.can_enter(user, self.allowed):
            if self.store.session(user):
                if hasattr(self.vk, "begin_response"):
                    self.vk.begin_response(user)
                self.vk.send(user, "У вас нет доступных проектов. Попросите добавить вас в проект", [])
                if hasattr(self.vk, "end_response"):
                    self.vk.end_response(user)
            return
        session = self.store.session(user)
        has_photos = any(a.get("type") == "photo" for a in message.get("attachments", []))
        if has_photos:
            message = self.vk.full_photo_message(message)
        if message.get("_callback_event_id"):
            event = "callback:" + str(message["_callback_event_id"])
        elif message.get("conversation_message_id"):
            event = "conversation:" + str(message["conversation_message_id"])
        elif message.get("id", 0) > 0:
            event = "id:" + str(message["id"])
        else:
            event = "content:" + hashlib.sha256(json.dumps(message, sort_keys=True).encode()).hexdigest()
        if has_photos:
            # A later delivery of the same VK message can contain additional photos.
            event += ":photos:" + hashlib.sha256(json.dumps(message.get("attachments", []), sort_keys=True).encode()).hexdigest()
        if self.store.message_handled(user, event):
            return
        session["last_message"] = max(message.get("id", 0), session.get("last_message", -1))
        self.store.save_session(user, session)
        if hasattr(self.vk, "begin_response"):
            self.vk.begin_response(user)
        processed = False
        try:
            if self.dispatch(user, message, session) is not False:
                processed = True
        except ValueError as exc:
            self.render(user, notice=str(exc))
        except Exception:
            self.render(user, notice="Операция не завершена. Черновик сохранён. Проверьте доступы и настройки API, затем повторите действие.")
        finally:
            if hasattr(self.vk, "end_response"):
                incoming = message if processed and not message.get("_callback_event_id") else None
                delivered = self.vk.end_response(user, incoming=incoming)
            else:
                delivered = True
        if processed and delivered:
            self.store.mark_message_handled(user, event)

    def dispatch(self, user, message, session):
        text = message.get("text", "").strip()
        payload = json.loads(message.get("payload") or "{}")
        action = payload.get("a")
        if action == "noop":
            return
        if text.lower() in ("начать", "start", "/start", "проекты") or not session:
            action = "projects"
        elif text.lower() in ("меню", "/menu", "меню проекта"):
            action = "project_home" if session.get("project") else "projects"
        if self.project_menus.handle_project_admin(user, action, payload, text, session):
            return
        if action not in {"projects", "project_page", "project", "project_new", "monitor", "monitor_open", "monitor_rotate", "monitor_rotate_confirm", "pmp_personal", "pmp_token"} and session.get("mode") != "pmp_token" and session.get("project") and not self.store.can_access(session["project"], user, self.allowed):
            session = {"last_message": session.get("last_message", -1), "view": "projects"}
            self.store.save_session(user, session)
            raise ValueError("Нет доступа к проекту")
        if action in {"projects", "project_page", "project", "project_new", "project_home", "project_cancel", "settings", "project_edit", "dates"}:
            session.pop("monitor_confirmation", None)
            session.pop("project_monitor_confirmation", None)
            session.pop("delete_confirmation", None)
            session.pop("member_input", None)
            session.pop("member_remove", None)
        if self.postmypost_menus.handle(user, action, payload, text, session):
            return
        if self.member_menus.handle(user, action, payload, text, session):
            return
        if self.google_menus.handle(user, action, session):
            return
        if self.project_menus.handle(user, action, payload, text, session):
            return
        projects = self.store.visible_projects(user, self.allowed)
        if action == "project":
            if payload.get("p") not in projects:
                raise ValueError("Проект не найден. Откройте список проектов")
            session.clear()
            session.update(project=payload["p"], last_message=message["id"])
            self.store.save_session(user, session)
            self.project_menus.show_home(user, projects[payload["p"]])
            return
        if session.get("project") not in projects:
            self.project_menus.show_projects(user)
            return
        project = projects[session["project"]]
        if action in {"project_home", "dates"}:
            self.project_menus.show_home(user, project)
            return
        if session.get("view") in PMP_SCREENS or session.get("view") in {"home", "settings", "projects", "create", "edit", "monitor", "monitor_rotate", "project_monitor", "project_monitor_rotate"}:
            self.render(user, notice="Выберите действие кнопкой текущего меню")
            return
        if session.get("project_revision") != project.get("revision", 1):
            raise ValueError("Настройки проекта изменились. Откройте задания заново через меню проекта")
        if action == "page":
            session["page"] = max(0, int(payload["page"]))
            session.pop("task", None)
            session["view"], session["mode"] = "dates", None
            self.store.save_session(user, session)
            self.show_dates(user, session)
            return
        if action == "task":
            task = session["tasks"][int(payload["i"])]
            session["task"], session["mode"] = task, None
            session["view"] = "task"
            session["pmp_stamp"] = self.scheduler.settings_stamp(project)
            self.store.save_session(user, session)
            self.vk.send(user, self.task_display(task), self.task_buttons(session, project))
            return
        if "task" not in session:
            raise ValueError("Выберите дату кнопкой")
        task = session["task"]
        key, draft = self.draft_for(session, project)
        if action == "task_home":
            session["mode"], session["view"] = None, "task"
            self.store.save_session(user, session)
            self.vk.send(user, self.task_display(task), self.task_buttons(session, project))
            return
        buttons = self.task_buttons(session, project)
        if action is not None and action not in {p["a"] for item in buttons for _, p in (item if isinstance(item, list) else [item])}:
            self.render(user, notice="Это действие сейчас недоступно. Выберите кнопку текущего меню")
            return
        if action == "preview":
            url = f"https://drive.google.com/drive/folders/{draft['folder']}" if draft["published"] and draft["folder"] else task.get("material_url")
            text = url or "Ссылка появится после отправки материалов в таблицу"
            if url and draft.get("dirty"):
                text += "\n\nПоследние изменения черновика ещё не отправлены. Нажмите «Отправить в таблицу», чтобы обновить материалы"
            self.vk.send(user, text, self.task_buttons(session, project))
            return
        if action == "approve":
            if draft.get("dirty"):
                raise ValueError("Сначала сохраните изменения в таблицу")
            google = self.google_for(project)
            stamp = self.scheduler.settings_stamp(project)
            def validate():
                current = self.store.projects().get(project["id"])
                current_stamp = self.scheduler.settings_stamp(project)
                if not current or not self.store.can_access(project["id"], user, self.allowed):
                    raise ValueError("Нет доступа к проекту")
                if current.get("revision", 1) != project.get("revision", 1) or current_stamp != stamp or session.get("pmp_stamp") != stamp:
                    raise ValueError("Настройки проекта или соцсети изменились. Откройте задание заново")
                saved = self.store.draft(key)
                if saved.get("dirty") or saved["text"] != draft["text"] or saved["photos"] != draft["photos"]:
                    raise ValueError("Черновик изменился во время отправки. Откройте задание заново")
                StatusSheets.validate_task(google, project, task, task.get("material_url"))
            validate()
            self.vk.send(user, "Создаю отложенную публикацию в Postmypost…", transient=True)
            remote_id = self.scheduler.schedule(project, task, key, draft, validate)
            validate()
            status = google.set_status(project, task, APPROVED, task.get("material_url")) or APPROVED
            draft["postmypost_id"] = remote_id
            draft["approved_schedule"] = self.scheduler.signature(project, task)
            draft["approved"] = True
            self.store.save_draft(key, draft)
            session["task"]["status"] = status
            self.store.save_session(user, session)
            remote_label = ", ".join(f"№{i}" for i in (remote_id if isinstance(remote_id, list) else [remote_id]))
            self.vk.send(user, f"{status}. Очередь Postmypost: {remote_label}. Дата: {task['day']} {task.get('time', '')} (МСК).", self.task_buttons(session, project))
            return
        if action == "publish":
            session["mode"], session["view"] = None, "task"
            self.store.save_session(user, session)
            self.vk.send(user, "Сохраняю материалы на Google Диск…", transient=True)
            url = publish(self.google_for(project), self.store, key, project, task)
            session["task"]["material_url"] = url
            plan = plan_columns(task["fields"])
            session["task"]["status"] = PLAN_REVIEW if plan else (PUBLISHED if task["day"] < datetime.now(self.zone).date().isoformat() else PLANNED)
            self.store.save_session(user, session)
            location = "в колонке «Готовая публикация»" if plan else "под описанием задания"
            self.vk.send(user, f"Ссылка записана {location}:\n" + url, self.task_buttons(session, project))
            return
        if action == "edit_text":
            session["mode"], session["view"] = "text", "text"
            self.store.save_session(user, session)
            self.vk.send(user, "Отправьте новый текст целиком. Он заменит текст черновика.\n\n" + draft["text"], self.task_buttons(session, project))
            return
        if session.get("mode") == "text" and not action:
            if not text:
                raise ValueError("Отправьте текст публикации")
            draft["text"], draft["dirty"] = text, True
            self.store.save_draft(key, draft)
            session["mode"], session["view"] = None, "task"
            self.store.save_session(user, session)
            self.vk.send(user, "Текст черновика обновлён. Для обновления папки нажмите кнопку сохранения.", self.task_buttons(session, project))
            return
        if action in {"remove_photo", "clear_photos"}:
            draft["photos"] = [photo for photo in draft["photos"] if action != "clear_photos" and photo["id"] != payload.get("id")]
            draft["dirty"] = True
            self.store.save_draft(key, draft)
            self.vk.send(user, f"В черновике {len(draft['photos'])}/9 фото. Можно прикрепить новые.", self.task_buttons(session, project))
            return
        if action == "generate":
            if self.missing_generation_settings(project):
                self.vk.send(user, self.generation_setup_message(project, user), self.task_buttons(session, project))
                return
            session["mode"] = "supplement"
            session["view"] = "supplement"
            self.store.save_session(user, session)
            self.vk.send(user, "Напишите дополнение к заданию или нажмите «Без дополнений». Повторная генерация заменит текст черновика.", self.task_buttons(session, project))
            return
        if action == "photos":
            session["mode"] = "photos"
            session["view"] = "photos"
            self.store.save_session(user, session)
            self.vk.send(user, f"Прикрепляйте фотографии как фото ВК. Сохранено {len(draft['photos'])}/9. Фото сохраняются автоматически. Нажмите «Назад», чтобы вернуться к заданию.", self.task_buttons(session, project))
            return
        if session.get("mode") == "supplement" and (not action or action == "no_supplement"):
            if self.missing_generation_settings(project):
                raise ValueError(self.generation_setup_message(project, user))
            if not text and action != "no_supplement":
                raise ValueError("Напишите дополнение текстом")
            description = assignment_from_task(task)
            self.vk.send(user, "Генерирую текст…", transient=True)
            draft["text"] = self.llm.generate(project, description, "" if action == "no_supplement" else text)
            draft["dirty"] = True
            self.store.save_draft(key, draft)
            session["mode"] = None
            session["view"] = "task"
            self.store.save_session(user, session)
            self.vk.send(user, draft["text"], self.task_buttons(session, project))
            return
        if session.get("mode") == "photos" or (not action and session.get("view") == "task" and any(a.get("type") == "photo" for a in message.get("attachments", []))):
            received = [a["photo"] for a in message.get("attachments", []) if a["type"] == "photo"]
            known = {p["id"] for p in draft["photos"]}
            photos = {photo_identity(p): p for p in received}
            photos = {k: p for k, p in photos.items() if k not in known}
            legacy_temporary = any("0" in p["id"].split("_") for p in draft["photos"])
            if len(draft["photos"]) + len(photos) > 9 and not legacy_temporary:
                raise ValueError("Не более 9 фотографий. Эта партия не сохранена")
            if not photos:
                raise ValueError("Прикрепите новые фотографии как фото ВК")
            directory = self.store.root / key
            directory.mkdir(exist_ok=True)
            failed = 0
            # Recover batches previously collapsed under IDs such as 1_0 / 0_0.
            temporary_hashes = set()
            for saved in draft["photos"]:
                if saved["id"].startswith("source_") or "0" in saved["id"].split("_"):
                    path = self.store.root / saved["path"]
                    if path.is_file():
                        temporary_hashes.add(hashlib.sha256(path.read_bytes()).hexdigest())
            previous_temporary_hashes = set(temporary_hashes)
            pending = []
            for photo_id, photo in photos.items():
                try:
                    size = photo_size(photo)
                    content = self.vk.download_photo(size["url"])
                    extension, mime = photo_format(content)
                except Exception:
                    failed += 1
                    continue
                fingerprint = hashlib.sha256(content).hexdigest()
                if fingerprint in previous_temporary_hashes or (photo_id.startswith("source_") and fingerprint in temporary_hashes):
                    continue
                pending.append((photo_id, content, extension, mime))
                if photo_id.startswith("source_"):
                    temporary_hashes.add(fingerprint)
            if len(draft["photos"]) + len(pending) > 9:
                raise ValueError("Не более 9 фотографий. Эта партия не сохранена")
            for photo_id, content, extension, mime in pending:
                filename = directory / f"{photo_id}.{extension}"
                filename.write_bytes(content)
                draft["photos"].append({"id": photo_id, "path": str(filename.relative_to(self.store.root)), "extension": extension, "mime": mime})
                draft["dirty"] = True
                self.store.save_draft(key, draft)
            notice = f"Получено от ВК: {len(received)} фото. Сохранено {len(draft['photos'])}/9 фото"
            if failed:
                notice += f". Не удалось скачать: {failed}. Пришлите их повторно; сохранённые фото не дублируются."
            if message.get("_photo_lookup_failed"):
                notice += ". Не удалось проверить полный список вложений ВК. Пришлите сообщение повторно."
            self.vk.send(user, notice, self.task_buttons(session, project))
            return False if failed or message.get("_photo_lookup_failed") else None
        raise ValueError("Выберите действие кнопкой меню")

    def show_dates(self, user, session):
        project = self.store.projects()[session["project"]]
        tasks = session.get("tasks", [])
        page = min(max(0, session.get("page", 0)), max(0, (len(tasks) - 1) // DATE_PAGE_SIZE))
        session["page"] = page
        self.store.save_session(user, session)
        date_buttons = []
        days = [t["day"] for t in tasks]
        for i, task in enumerate(tasks):
            if page * DATE_PAGE_SIZE <= i < (page + 1) * DATE_PAGE_SIZE:
                label = f"{datetime.fromisoformat(task['day']):%d.%m.%Y} — {task['weekday']}"
                if task.get("time"):
                    label += " · " + task["time"]
                if plan_columns(task["fields"]) and (platform := plan_field(task, "площадка")):
                    label += " · " + platform
                if task.get("status") in (APPROVED, PLAN_READY):
                    label = "🟢 " + label
                elif task.get("status") == PLAN_CHANGES:
                    label = "🔴 " + label
                elif task.get("status") == PLAN_REVIEW or task.get("material_url"):
                    label = "🟡 " + label
                if days.count(task["day"]) > 1:
                    label += f" · {task['row']}"
                date_buttons.append((label, {"a": "task", "i": i}))
        rows = [[date_buttons[i], date_buttons[i + DATE_COLUMN_SIZE] if i + DATE_COLUMN_SIZE < len(date_buttons) else ("\u2800", {"a": "noop", "_callback": True})]
                for i in range(min(DATE_COLUMN_SIZE, len(date_buttons)))]
        pagination = []
        if page:
            pagination.append(("Назад", {"a": "page", "page": page - 1}))
        if (page + 1) * DATE_PAGE_SIZE < len(tasks):
            pagination.append(("Далее", {"a": "page", "page": page + 1}))
        if pagination:
            rows.append(pagination)
        rows.extend([[("Настройки", {"a": "settings"})], [("Все проекты", {"a": "projects"})]])
        status = session.get("dates_error") or ("Выберите дату" if tasks else "Будущих дат нет")
        self.vk.send(user, f"Проект «{project['name']}»\n{status}", rows)


def main():
    load_dotenv()
    required = [k for k in ("VK_TOKEN", "VK_GROUP_ID", "VK_ALLOWED_USERS") if not os.getenv(k)]
    if required:
        raise SystemExit("Заполните переменные: " + ", ".join(required))
    config_path = Path(os.getenv("APP_CONFIG") or "config.json")
    config = json.loads(config_path.read_text()) if config_path.exists() else {}
    vk = VK(os.environ["VK_TOKEN"], int(os.environ["VK_GROUP_ID"]))
    store = Store(os.getenv("APP_DATA", "data"))
    store.seed_projects(config.get("projects", []))
    connections = connections_from_env(store)
    bot = Bot(config, store, vk, ProjectGoogle(connections), GenAPI(),
              {int(x.strip()) for x in os.environ["VK_ALLOWED_USERS"].split(",") if x.strip()}, connections)
    Thread(target=statistics_loop, args=(store.root, bot.allowed), daemon=True).start()
    vk.run(bot.handle, maintenance=bot.refresh_statuses)


if __name__ == "__main__":
    main()
