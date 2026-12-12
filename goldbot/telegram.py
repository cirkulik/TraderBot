"""Telegram: рассылка сигналов подписчикам, команды и выбор языка (только stdlib)."""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

from . import i18n, intervals
from .config import ROOT
from .subscribers import ACTIVE, BLOCKED, PAUSED, SubscriberStore
from .weekend import DEFAULT_TZ, is_weekend

API_URL = "https://api.telegram.org/bot{token}/{method}"
MAX_TEXT = 4000

STATUS_ICONS = {ACTIVE: "✅", PAUSED: "⏸", BLOCKED: "🚫"}


def api_call(token: str, method: str, http_timeout: float = 10.0, **params) -> dict:
    """Вызывает метод Bot API. Возвращает dict с полем ok, без исключений."""
    clean = {k: v for k, v in params.items() if v is not None}
    data = urllib.parse.urlencode(clean).encode("utf-8")
    request = urllib.request.Request(API_URL.format(token=token, method=method), data=data)
    try:
        with urllib.request.urlopen(request, timeout=http_timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        try:
            payload = json.loads(body)
        except json.JSONDecodeError:
            payload = {"ok": False, "description": body or str(exc)}
        payload.setdefault("ok", False)
        return payload
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return {"ok": False, "description": f"сеть: {exc}"}


def api_send_photo(
    token: str,
    chat_id: str,
    path: str | Path,
    caption: str = "",
    http_timeout: float = 30.0,
) -> dict:
    """Отправляет картинку через sendPhoto (multipart/form-data, только stdlib)."""
    file_path = Path(path)
    if not file_path.exists():
        return {"ok": False, "description": f"нет файла: {file_path}"}

    boundary = "----goldbot" + uuid.uuid4().hex
    body = bytearray()

    def field(name: str, value: str) -> None:
        body.extend(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{value}\r\n".encode("utf-8")
        )

    field("chat_id", str(chat_id))
    if caption:
        field("caption", caption[:1000])
    body.extend(
        f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; '
        f'filename="{file_path.name}"\r\nContent-Type: image/png\r\n\r\n'.encode("utf-8")
    )
    body.extend(file_path.read_bytes())
    body.extend(f"\r\n--{boundary}--\r\n".encode("utf-8"))

    request = urllib.request.Request(
        API_URL.format(token=token, method="sendPhoto"),
        data=bytes(body),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    try:
        with urllib.request.urlopen(request, timeout=http_timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        text = exc.read().decode("utf-8", "replace")
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            payload = {"ok": False, "description": text or str(exc)}
        payload.setdefault("ok", False)
        return payload
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return {"ok": False, "description": f"сеть: {exc}"}


class TelegramNotifier:
    """Отправка в один чат. Оставлено для telegram_setup.py."""
    def __init__(
        self,
        token: str = "",
        chat_id: str = "",
        enabled: bool = True,
        timeout: float = 10.0,
    ):
        self.token = str(token or "").strip()
        self.chat_id = str(chat_id or "").strip()
        self.timeout = float(timeout)
        self.enabled = bool(enabled) and bool(self.token) and bool(self.chat_id)

    @classmethod
    def from_config(cls, cfg: dict) -> "TelegramNotifier":
        params = cfg.get("telegram", {}) or {}
        return cls(
            token=params.get("token", ""),
            chat_id=params.get("chat_id", ""),
            enabled=bool(params.get("enabled", False)),
            timeout=float(params.get("timeout_seconds", 10)),
        )

    def send(self, text: str) -> bool:
        if not self.enabled:
            return False
        payload = api_call(
            self.token,
            "sendMessage",
            http_timeout=self.timeout,
            chat_id=self.chat_id,
            text=text,
            disable_web_page_preview="true",
        )
        if not payload.get("ok"):
            print(f"[telegram] сообщение не отправлено: {payload.get('description')}")
            return False
        return True


class TelegramBot:
    """Рассылка подписчикам + обработка команд /start, /stop, /lang и админских."""

    def __init__(
        self,
        token: str = "",
        admin_chat_id: str = "",
        store: SubscriberStore | None = None,
        enabled: bool = True,
        timeout: float = 10.0,
        default_lang: str = i18n.DEFAULT_LANG,
        poll_commands: bool = True,
        hourly_lang: str = "",
        skip_weekend: bool = False,
        weekend_tz: str = DEFAULT_TZ,
    ):
        self.token = str(token or "").strip()
        self.admin_chat_id = str(admin_chat_id or "").strip()
        self.store = store or SubscriberStore(ROOT / "data" / "goldbot.db")
        self.timeout = float(timeout)
        self.default_lang = i18n.normalize_lang(default_lang)
        self.poll_commands = bool(poll_commands)
        self.skip_weekend = bool(skip_weekend)
        self.weekend_tz = str(weekend_tz or DEFAULT_TZ)
        self.enabled = bool(enabled) and bool(self.token)
        # Язык каналов по умолчанию (у канала нет своего /lang — его задаёт админ).
        self.hourly_lang = i18n.normalize_lang(hourly_lang or default_lang)
        self.username = ""

    @classmethod
    def from_config(cls, cfg: dict, store: SubscriberStore | None = None) -> "TelegramBot":
        params = cfg.get("telegram", {}) or {}
        hourly = cfg.get("hourly", {}) or {}
        path = params.get("db_path") or "data/goldbot.db"
        if store is None:
            store = SubscriberStore(ROOT / path)
        return cls(
            token=params.get("token", ""),
            admin_chat_id=params.get("chat_id", ""),
            store=store,
            enabled=bool(params.get("enabled", False)),
            timeout=float(params.get("timeout_seconds", 10)),
            default_lang=params.get("default_lang", i18n.DEFAULT_LANG),
            poll_commands=bool(params.get("poll_commands", True)),
            hourly_lang=hourly.get("lang", ""),
            skip_weekend=bool(params.get("skip_weekend", True)),
            weekend_tz=str(params.get("weekend_tz") or DEFAULT_TZ),
        )

    # ------------------------------------------------------------- отправка
    def send(self, chat_id: str | int, text: str, reply_markup: str | None = None) -> bool:
        if not self.enabled:
            return False
        if self.skip_weekend and is_weekend(self.weekend_tz):
            return False
        payload = api_call(
            self.token,
            "sendMessage",
            http_timeout=self.timeout,
            chat_id=str(chat_id),
            text=text[:MAX_TEXT],
            disable_web_page_preview="true",
            reply_markup=reply_markup,
        )
        if not payload.get("ok"):
            print(f"[telegram] {chat_id}: {payload.get('description')}")
            return False
        return True

    def send_photo(self, chat_id: str | int, path: str | Path, caption: str = "") -> bool:
        """Отправляет картинку с подписью. При ошибке — только текст."""
        if not self.enabled:
            return False
        if self.skip_weekend and is_weekend(self.weekend_tz):
            return False
        payload = api_send_photo(
            self.token, str(chat_id), path, caption, http_timeout=self.timeout * 3
        )
        if not payload.get("ok"):
            print(f"[telegram] фото не отправлено: {payload.get('description')}")
            if caption:
                return self.send(chat_id, caption)
            return False
        return True

    def broadcast(self, render) -> int:
        """Отправляет каждому активному подписчику текст на его языке.

        Группы пропускаются: туда идёт только часовой разбор, не сигналы.
        """
        if not self.enabled:
            return 0
        if self.skip_weekend and is_weekend(self.weekend_tz):
            return 0
        sent = 0
        for user in self.store.active():
            if not user.get("started"):
                # Telegram не даёт писать тому, кто ни разу не запускал бота.
                continue
            if self.is_group_chat(user["chat_id"]):
                continue
            lang = self._user_lang(user)
            if self.send(user["chat_id"], render(lang)):
                sent += 1
        return sent

    @staticmethod
    def is_group_chat(chat_id: str | int) -> bool:
        """Группы и каналы в Telegram имеют отрицательный id."""
        return str(chat_id).startswith("-")

    def notify_admin(self, text: str, reply_markup: str | None = None) -> bool:
        if not self.admin_chat_id:
            return False
        return self.send(self.admin_chat_id, text, reply_markup=reply_markup)

    def admin_lang(self) -> str:
        """Язык администратора (для стартового сообщения и ответов)."""
        return self._admin_lang()

    def active_recipients(self, due: set[int] | None = None) -> list[tuple[str, str]]:
        """[(chat_id, lang)] — все, кому бот имеет право писать.

        `due` — какие интервалы отправляются в этот слот (30/60). Если
        передан, остаются только те, у кого такой интервал включён.
        Подписчики, которые ни разу не нажимали Start, пропускаются: Telegram
        не даёт им писать. Админ добавляется, даже если его нет в базе.
        """
        out: list[tuple[str, str]] = []
        seen: set[str] = set()
        for user in self.store.active():
            chat_id = str(user.get("chat_id") or "")
            if not chat_id or chat_id == "None" or chat_id in seen:
                continue
            if not user.get("started"):
                continue
            if due is not None and not set(intervals.parse(user.get("intervals"))) & due:
                continue
            seen.add(chat_id)
            out.append((chat_id, self._user_lang(user)))
        if self.admin_chat_id and self.admin_chat_id not in seen:
            if due is None or intervals.DEFAULT in due:
                out.append((self.admin_chat_id, self._admin_lang()))
        return out

    def report_recipients(self, due: set[int] | None = None) -> list[tuple[str, str, int]]:
        """[(chat_id, lang, interval)] — кому и какой отчёт отправлять.

        У каждого получателя свой набор интервалов (`5,30`). Если слот общий
        для нескольких из них, уходит самый крупный: на :01 канал с 5 и 60
        получает один часовой отчёт, а не два сообщения подряд.
        """
        out: list[tuple[str, str, int]] = []
        seen: set[str] = set()
        for user in self.store.active():
            chat_id = str(user.get("chat_id") or "")
            if not chat_id or chat_id == "None" or chat_id in seen:
                continue
            if not user.get("started"):
                continue
            own = set(intervals.parse(user.get("intervals")))
            if due is None:
                interval = max(own)
            else:
                common = own & due
                if not common:
                    continue
                interval = max(common)
            seen.add(chat_id)
            out.append((chat_id, self._user_lang(user), interval))

        if self.admin_chat_id and self.admin_chat_id not in seen:
            admin = self.store.get(self.admin_chat_id) or {}
            own = set(intervals.parse(admin.get("intervals")))
            if due is None:
                interval = max(own)
            else:
                common = own & due
                interval = max(common) if common else None
            if interval is not None:
                out.append((self.admin_chat_id, self._admin_lang(), interval))
        return out

    # ------------------------------------------------------------- настройка
    def prepare(self) -> str:
        """Снимает вебхук (иначе getUpdates не работает) и узнаёт username бота."""
        if not self.enabled:
            return ""
        api_call(self.token, "deleteWebhook", http_timeout=self.timeout)
        me = api_call(self.token, "getMe", http_timeout=self.timeout)
        if me.get("ok"):
            self.username = str((me.get("result") or {}).get("username", ""))
        self._seed_admin()
        return self.username

    def _seed_admin(self) -> None:
        """Админ из config.json всегда в списке — иначе он не получит сигналы."""
        if not self.admin_chat_id:
            return
        user = self.store.get(self.admin_chat_id)
        if user is None:
            self.store.upsert(
                self.admin_chat_id,
                name="admin",
                status=ACTIVE,
                lang=self.default_lang,
                started=1,
            )
        elif user.get("status") != ACTIVE or not user.get("started"):
            self.store.upsert(self.admin_chat_id, status=ACTIVE, started=1)

    # --------------------------------------------------------------- команды
    def poll(self) -> int:
        """Забирает новые сообщения и команды. Возвращает число обработанных."""
        if not self.enabled or not self.poll_commands:
            return 0
        offset = self.store.last_update_id
        payload = api_call(
            self.token,
            "getUpdates",
            http_timeout=self.timeout,
            timeout=0,
            offset=offset or None,
            allowed_updates=json.dumps(["message", "callback_query", "my_chat_member"]),
        )
        if not payload.get("ok"):
            print(f"[telegram] getUpdates: {payload.get('description')}")
            return 0
        handled = 0
        for update in payload.get("result", []):
            try:
                self._handle_update(update)
                if "update_id" in update:
                    self.store.set_last_update_id(int(update["update_id"]) + 1)
                handled += 1
            except Exception as exc:  # noqa: BLE001 - команда не должна ронять бота
                print(f"[telegram] ошибка обработки команды: {exc}")
        return handled

    def _handle_update(self, update: dict) -> None:
        if "callback_query" in update:
            self._handle_callback(update["callback_query"])
            return
        if "my_chat_member" in update:
            self._handle_membership(update["my_chat_member"])
            return
        message = update.get("message") or update.get("edited_message")
        if message:
            self._handle_message(message)

    def _handle_membership(self, member: dict) -> None:
        """Бота добавили в группу/канал или убрали оттуда.

        Подключаем только если добавлял сам админ. В канал ничего не пишем:
        он должен получать лишь часовой анализ. Все настройки — в личке админа.
        """
        chat = member.get("chat") or {}
        chat_id = str(chat.get("id") or "")
        kind = chat.get("type") or ""
        if not chat_id or kind not in ("group", "supergroup", "channel"):
            return

        status = str((member.get("new_chat_member") or {}).get("status") or "")
        actor = str((member.get("from") or {}).get("id") or "")
        title = str(chat.get("title") or chat_id)
        where = "канал" if kind == "channel" else "группу"

        if status in ("left", "kicked"):
            user = self.store.get(chat_id)
            if user and user.get("status") == ACTIVE:
                self.store.set_status(chat_id, BLOCKED)
                self.notify_admin(f"Бот удалён из {where} «{title}» — рассылка остановлена.")
            return

        if status not in ("member", "administrator", "creator"):
            return

        if actor != str(self.admin_chat_id):
            self.notify_admin(
                f"Бота добавили в {where} «{title}» ({chat_id}), но добавлял не админ.\n"
                f"Доступ не выдан. Если это ваш канал: /channel {chat_id} on"
            )
            return

        self.store.upsert(
            chat_id,
            name=title,
            username=str(chat.get("username") or ""),
            status=ACTIVE,
            started=1,
        )
        lang = self._user_lang(self.store.get(chat_id) or {})

        if kind == "channel":
            if status != "administrator":
                self.notify_admin(
                    f"Канал «{title}» подключён, но бот не администратор — писать туда "
                    f"он не сможет. Выдайте боту право публиковать сообщения."
                )
            else:
                self.notify_admin(
                    f"✅ Канал «{title}» подключён.\n"
                    f"Анализ XAUUSD M5 будет уходить по расписанию (по умолчанию раз в час).\n"
                    f"Язык: {i18n.LANGUAGE_NAMES.get(lang, lang)}.\n"
                    f"Изменить: /channel {chat_id} ru|az · 30 60 · on|off\n"
                    f"Список: /channels"
                )
            return

        self.send(chat_id, i18n.t(lang, "group_added"), self._main_keyboard(chat_id))
        self.notify_admin(
            f"Группа «{title}» подключена — туда пойдёт только разбор уровней, "
            f"сигналы остаются в личных сообщениях.\n"
            f"Язык группы: /lang (сейчас {i18n.LANGUAGE_NAMES.get(lang, lang)})."
        )

    def _handle_message(self, message: dict) -> None:
        chat = message.get("chat") or {}
        chat_id = str(chat.get("id") or "")
        if not chat_id or chat_id == "None":
            return
        if (chat.get("type") or "") == "channel":
            # В канал бот пишет только анализ. Никаких ответов на сообщения.
            return
        is_group = (chat.get("type") or "") in ("group", "supergroup")
        sender = message.get("from") or {}
        name = (
            chat.get("title")
            or chat.get("first_name")
            or sender.get("first_name")
            or chat.get("username")
            or chat_id
        )
        username = str(sender.get("username") or "")
        contact = self._contact_fields(name, username, chat_id)

        user = self.store.get(chat_id)
        if user is None:
            if is_group:
                # Незнакомую группу не записываем: доступ выдаётся только
                # когда бота добавил админ (my_chat_member) или через /allow.
                return
            is_admin = self._is_admin(chat_id)
            self.store.upsert(
                chat_id,
                **contact,
                lang="",
                status=ACTIVE if is_admin else BLOCKED,
                started=1,
            )
            if not is_admin:
                # Незнакомого запоминаем, но не отвечаем и доступа не даём.
                return
            user = self.store.get(chat_id)
        elif self._is_admin(chat_id):
            user = self.store.upsert(chat_id, **contact, status=ACTIVE, started=1)
        elif user.get("status") == BLOCKED:
            # Контакт обновляем (чтобы админ мог добавить по @username), но молчим.
            self.store.upsert(chat_id, started=1, **contact)
            return
        else:
            user = self.store.upsert(chat_id, started=1, **contact)

        lang = self._user_lang(user or {})

        text = (message.get("text") or "").strip()
        button = text.lower()
        if button == "start":
            command, arg = "/start", ""
        elif button == "stop":
            command, arg = "/stop", ""
        elif button == "lang":
            command, arg = "/lang", ""
        elif button == "tf":
            command, arg = "/tf", ""
        elif button == "channels":
            command, arg = "/channels", ""
        elif text.startswith("/"):
            command, _, arg = text.partition(" ")
            command = command.split("@")[0].lower()
            arg = arg.strip()
        else:
            self.send(chat_id, i18n.t(lang, "help"), self._main_keyboard(chat_id))
            return

        if command == "/start":
            self._cmd_start(chat_id, user or {}, lang)
        elif command == "/stop":
            self._cmd_stop(chat_id, user or {}, lang)
        elif command == "/lang":
            self.send(chat_id, i18n.t(lang, "choose_lang"), self._lang_keyboard())
        elif command in ("/tf", "/interval", "/timeframe"):
            self._cmd_tf(chat_id, lang)
        elif command in ("/users", "/allow", "/deny", "/remove", "/channels", "/channel"):
            self._cmd_admin(command, arg, chat_id, lang)
        else:
            self.send(chat_id, i18n.t(lang, "help"))

    def _cmd_start(self, chat_id: str, user: dict, lang: str) -> None:
        # Язык спрашиваем только пока он не выбран.
        if not user.get("lang"):
            self.send(chat_id, i18n.t(lang, "choose_lang"), self._lang_keyboard())
            return

        if self.is_group_chat(chat_id):
            if user.get("status") == PAUSED:
                self.store.set_status(chat_id, ACTIVE)
            self.send(chat_id, i18n.t(lang, "group_added"), self._main_keyboard(chat_id))
            return

        if self._is_admin(chat_id):
            self.send(chat_id, i18n.t(lang, "welcome_admin"), self._main_keyboard(chat_id))
            return

        if user.get("status") == PAUSED:
            self.store.set_status(chat_id, ACTIVE)
        self.send(chat_id, i18n.t(lang, "welcome"), self._main_keyboard(chat_id))

    def _welcome_text(self, chat_id: str, lang: str) -> str:
        """Приветствие зависит от того, группа это или личный чат."""
        if self.is_group_chat(chat_id):
            return i18n.t(lang, "group_added")
        if self._is_admin(chat_id):
            return i18n.t(lang, "welcome_admin")
        return i18n.t(lang, "welcome")

    def _cmd_stop(self, chat_id: str, user: dict, lang: str) -> None:
        if self._is_admin(chat_id):
            self.send(chat_id, i18n.t(lang, "admin_no_stop"), self._main_keyboard(chat_id))
            return
        self.store.set_status(chat_id, PAUSED)
        self.send(chat_id, i18n.t(lang, "paused"), self._main_keyboard(chat_id))

    def _cmd_tf(self, chat_id: str, lang: str) -> None:
        """Личный выбор: какие отчёты присылать (30/60 или все)."""
        if self.is_group_chat(chat_id):
            self.send(chat_id, i18n.t(lang, "tf_group"))
            return
        user = self.store.get(chat_id) or {}
        period = intervals.label(intervals.parse(user.get("intervals")), lang)
        self.send(
            chat_id,
            i18n.t(lang, "tf_choose", period=period),
            self._tf_keyboard(user, lang),
        )

    def _cmd_admin(self, command: str, arg: str, chat_id: str, lang: str) -> None:
        if not self._is_admin(chat_id):
            self.send(chat_id, i18n.t(lang, "not_admin"))
            return
        if command == "/users":
            self._send_users(chat_id, lang)
            return
        if command == "/channels":
            self._send_channels(chat_id, lang)
            return
        if command == "/channel":
            self._cmd_channel(arg, chat_id, lang)
            return
        if not arg:
            self.send(chat_id, i18n.t(lang, "admin_need_ref", command=command))
            return

        ref = arg.split()[0]
        target = self.store.find(ref)
        if target and str(target["chat_id"]) == self.admin_chat_id:
            self.send(chat_id, i18n.t(lang, "admin_self"))
            return

        if command == "/allow":
            self._allow(ref, target, chat_id, lang)
        elif command == "/remove":
            self._remove(ref, target, chat_id, lang)
        else:  # /deny
            self._revoke(ref, target, chat_id, lang)

    def _send_channels(self, chat_id: str, lang: str) -> None:
        """Список каналов и групп: id, название, язык, статус."""
        rows = [u for u in self.store.users().values() if self.is_group_chat(u["chat_id"])]
        if not rows:
            self.send(chat_id, i18n.t(lang, "channels_empty"))
            return
        lines = [i18n.t(lang, "channels_title")]
        for user in sorted(rows, key=lambda r: str(r.get("name") or "")):
            mark = "✅" if user.get("status") == ACTIVE else "⏸"
            code = self._user_lang(user)
            period = intervals.label(intervals.parse(user.get("intervals")), code)
            lines.append(
                f"{mark} {user.get('name') or user['chat_id']}\n"
                f"    {user['chat_id']} · {code} · {period}"
            )
        lines.append("")
        lines.append(i18n.t(lang, "channels_hint"))
        self.send(chat_id, "\n".join(lines))

    def _cmd_channel(self, arg: str, chat_id: str, lang: str) -> None:
        """Настройка канала из лички админа: язык, вкл/выкл, интервалы."""
        parts = arg.split()
        if len(parts) < 2:
            self.send(chat_id, i18n.t(lang, "channel_usage"))
            return
        ref = parts[0]
        values = [part.lower() for part in parts[1:]]
        target = self.store.find(ref)
        if target is None or not self.is_group_chat(target["chat_id"]):
            self.send(chat_id, i18n.t(lang, "channel_not_found", ref=ref))
            return

        name = target.get("name") or target["chat_id"]
        value = values[0]
        if len(values) == 1 and value in i18n.LANGUAGES:
            self.store.upsert(target["chat_id"], lang=value)
            self.send(chat_id, i18n.t(lang, "channel_lang_set", name=name, code=value))
            return
        if len(values) == 1 and value in ("on", "off"):
            self.store.set_status(target["chat_id"], ACTIVE if value == "on" else PAUSED)
            key = "channel_on" if value == "on" else "channel_off"
            self.send(chat_id, i18n.t(lang, key, name=name))
            return

        raw = " ".join(values)
        wanted = (
            list(intervals.SUPPORTED)
            if raw in intervals.ALL_ALIASES
            else intervals.normalize(raw.split())
        )
        if not wanted:
            self.send(chat_id, i18n.t(lang, "channel_usage"))
            return
        self.store.set_intervals(target["chat_id"], wanted)
        self.send(
            chat_id,
            i18n.t(
                lang,
                "channel_intervals_set",
                name=name,
                period=intervals.label(wanted, lang),
            ),
        )

    def _allow(self, ref: str, target: dict | None, by_chat_id: str, by_lang: str) -> None:
        known = target is not None
        if target is None:
            if not ref.isdigit():
                self.send(by_chat_id, i18n.t(by_lang, "admin_not_found_username"))
                return
            # Добавление по ID работает, даже если человек ещё не писал боту.
            target = self.store.upsert(ref, status=ACTIVE)
        else:
            target = self.store.set_status(target["chat_id"], ACTIVE) or target
        name = target.get("name") or target["chat_id"]
        key = "admin_added" if known else "admin_added_not_started"
        self.send(
            by_chat_id,
            i18n.t(by_lang, key, name=name, chat_id=target["chat_id"]),
        )
        if known:
            user_lang = self._user_lang(target)
            self.send(
                target["chat_id"],
                i18n.t(user_lang, "user_allowed_you"),
                self._main_keyboard(target["chat_id"]),
            )

    def _revoke(self, ref: str, target: dict | None, by_chat_id: str, by_lang: str) -> None:
        if target is None:
            self.send(by_chat_id, i18n.t(by_lang, "admin_not_found", ref=ref))
            return
        target = self.store.set_status(target["chat_id"], BLOCKED) or target
        name = target.get("name") or target["chat_id"]
        self.send(
            by_chat_id,
            i18n.t(by_lang, "admin_revoked", name=name, chat_id=target["chat_id"]),
        )
        self.send(
            target["chat_id"],
            i18n.t(self._user_lang(target), "user_revoked_you"),
        )

    def _remove(self, ref: str, target: dict | None, by_chat_id: str, by_lang: str) -> None:
        if target is None:
            self.send(by_chat_id, i18n.t(by_lang, "admin_not_found", ref=ref))
            return
        name = target.get("name") or target["chat_id"]
        self.store.remove(target["chat_id"])
        self.send(
            by_chat_id,
            i18n.t(by_lang, "admin_removed", name=name, chat_id=target["chat_id"]),
        )

    def _send_users(self, chat_id: str, lang: str) -> None:
        users = self.store.users()
        if not users:
            self.send(chat_id, i18n.t(lang, "admin_users_empty"))
            return
        order = {ACTIVE: 0, PAUSED: 1, BLOCKED: 2}
        rows = sorted(
            users.values(),
            key=lambda u: (order.get(u.get("status"), 9), str(u.get("name", ""))),
        )
        lines = [i18n.t(lang, "admin_users_header", count=len(rows))]
        for user in rows:
            icon = STATUS_ICONS.get(user.get("status"), "•")
            handle = f" @{user['username']}" if user.get("username") else ""
            suffix = "" if user.get("started") else f" · {i18n.t(lang, 'users_not_started')}"
            lines.append(
                f"{icon} {user.get('name') or user['chat_id']}{handle} — "
                f"{user['chat_id']}, {user.get('lang') or self.default_lang}{suffix}"
            )
        self.send(chat_id, "\n".join(lines))

    # ---------------------------------------------------------------- кнопки
    def _handle_callback(self, callback: dict) -> None:
        data = str(callback.get("data") or "")
        message = callback.get("message") or {}
        chat_id = str((message.get("chat") or {}).get("id") or "")
        api_call(
            self.token,
            "answerCallbackQuery",
            http_timeout=self.timeout,
            callback_query_id=callback.get("id"),
        )
        if not chat_id:
            return

        user = self.store.get(chat_id)
        if user is None or (
            user.get("status") == BLOCKED and not self._is_admin(chat_id)
        ):
            return

        if data.startswith("lang:"):
            old = self.store.get(chat_id) or {}
            had_lang = bool(old.get("lang"))
            lang = i18n.normalize_lang(data.split(":", 1)[1])
            self.store.set_lang(chat_id, lang)
            self.send(
                chat_id,
                i18n.t(lang, "lang_set", name=i18n.LANGUAGE_NAMES[lang]),
                self._main_keyboard(chat_id),
            )
            if not had_lang:
                self.send(
                    chat_id,
                    self._welcome_text(chat_id, lang),
                    self._main_keyboard(chat_id),
                )
            return

        if data.startswith("tf:"):
            lang = self._user_lang(user)
            if self.is_group_chat(chat_id):
                self.send(chat_id, i18n.t(lang, "tf_group"))
                return
            value = data.split(":", 1)[1]
            wanted = (
                list(intervals.SUPPORTED)
                if value in intervals.ALL_ALIASES or value == "all"
                else intervals.normalize([value])
            )
            if not wanted:
                return
            self.store.set_intervals(chat_id, wanted)
            message_id = message.get("message_id")
            if message_id:
                api_call(
                    self.token,
                    "editMessageReplyMarkup",
                    http_timeout=self.timeout,
                    chat_id=chat_id,
                    message_id=message_id,
                    reply_markup=self._tf_keyboard(
                        self.store.get(chat_id) or {}, lang
                    ),
                )
            self.send(
                chat_id,
                i18n.t(lang, "tf_set", period=intervals.label(wanted, lang)),
                self._main_keyboard(chat_id),
            )

    # ---------------------------------------------------------------- утилиты
    def _main_keyboard(self, chat_id: str | None = None) -> str:
        """Постоянная клавиатура: Start / Stop / Lang, в личке — TF, у админа — Channels."""
        rows = [[{"text": "Start"}, {"text": "Stop"}, {"text": "Lang"}]]
        extra: list[dict] = []
        if chat_id and not self.is_group_chat(chat_id):
            extra.append({"text": "TF"})
        if chat_id and self._is_admin(chat_id):
            extra.append({"text": "Channels"})
        if extra:
            rows.append(extra)
        return json.dumps(
            {
                "keyboard": rows,
                "resize_keyboard": True,
                "is_persistent": True,
            }
        )

    def _contact_fields(self, name: str, username: str, chat_id: str) -> dict:
        """Не перезаписываем сохранённые имя/username пустыми значениями."""
        fields: dict = {}
        if username:
            fields["username"] = username
        if name and name != chat_id:
            fields["name"] = name
        return fields

    def _lang_keyboard(self) -> str:
        buttons = [
            {"text": label, "callback_data": f"lang:{code}"}
            for code, label in i18n.LANGUAGES.items()
        ]
        return json.dumps({"inline_keyboard": [buttons]})

    def _tf_keyboard(self, user: dict, lang: str) -> str:
        """Кнопки выбора отчётов: 30/60 и «все». Текущий выбор с галочкой."""
        current = set(intervals.parse(user.get("intervals")))
        buttons = [
            {
                "text": ("✅ " if current == {value} else "") + intervals.label([value], lang),
                "callback_data": f"tf:{value}",
            }
            for value in intervals.SUPPORTED
        ]
        all_mark = "✅ " if current == set(intervals.SUPPORTED) else ""
        return json.dumps(
            {
                "inline_keyboard": [
                    buttons,
                    [{"text": all_mark + i18n.t(lang, "tf_all"), "callback_data": "tf:all"}],
                ]
            }
        )

    def _is_admin(self, chat_id: str | int) -> bool:
        return bool(self.admin_chat_id) and str(chat_id) == self.admin_chat_id

    def _admin_lang(self) -> str:
        user = self.store.get(self.admin_chat_id) if self.admin_chat_id else None
        return self._user_lang(user or {})

    def _user_lang(self, user: dict) -> str:
        lang = user.get("lang")
        if not lang and self.is_group_chat(user.get("chat_id") or ""):
            # У канала/группы своего /lang нет — берём язык отчёта.
            return self.hourly_lang
        return i18n.normalize_lang(lang or self.default_lang)


# ------------------------------------------------------------------ сообщения
def format_signal_message(
    sig, lang: str = i18n.DEFAULT_LANG, stats: dict | None = None
) -> str:
    """Сигнал для Telegram на нужном языке."""
    code = i18n.normalize_lang(lang)
    arrow = "🟢 BUY" if sig.direction == "BUY" else "🔴 SELL"
    risk_dist = sig.entry - sig.sl if sig.direction == "BUY" else sig.sl - sig.entry
    items = getattr(sig, "reason_items", None) or []
    reasons = (
        [i18n.render_reason(item, code) for item in items]
        if items
        else list(getattr(sig, "reasons", []))
    )
    head = i18n.SIGNAL_TEMPLATE[code].format(
        arrow=arrow,
        label=i18n.setup_label(sig.setup, code),
        stats=_stats_block(sig, stats, code),
        entry=sig.entry,
        sl=sig.sl,
        tp=sig.tp,
        risk=risk_dist,
        rr=sig.rr,
        points=risk_dist / 0.01,
        spread=sig.spread_points,
        confidence=sig.confidence,
        bars=sig.time_exit_bars,
        hours=sig.time_exit_bars * 5 / 60,
    )
    return head + "\n" + "\n".join(f"• {reason}" for reason in reasons)


def _stats_block(sig, stats: dict | None, code: str) -> str:
    """Две пары строк: подпись окна и под ней числа."""
    if not stats:
        return ""
    block = []
    for days in ("7", "14"):
        item = (stats.get(days) or {}).get(sig.setup)
        if item is None:
            continue
        block.append(i18n.STATS_LABEL[code].format(days=days))
        if item.get("n"):
            block.append(
                i18n.STATS_VALUE[code].format(
                    n=item["n"],
                    wr=item.get("wr", 0.0),
                    displaced=item.get("displaced", 0),
                )
            )
        else:
            block.append(i18n.STATS_EMPTY_VALUE[code])
    return "\n" + "".join(f"{line}\n" for line in block)


def format_close_message(trade: dict, lang: str = i18n.DEFAULT_LANG) -> str:
    """Сообщение о закрытии отслеживаемой сделки на нужном языке."""
    code = i18n.normalize_lang(lang)
    result_r = float(trade["result_r"])
    result_points = float(trade["result_points"])
    if result_r > 0:
        icon = "✅"
    elif result_r < 0:
        icon = "❌"
    else:
        icon = "➖"
    sign = "+" if result_r >= 0 else ""
    label = i18n.setup_label(str(trade.get("setup", "")), code) or trade.get(
        "setup_label", ""
    )
    text = i18n.CLOSE_TEMPLATE[code].format(
        icon=icon,
        direction=trade.get("direction", ""),
        label=label,
        reason=trade.get("reason", ""),
        sign=sign,
        r=result_r,
        points=result_points,
    )
    gap = trade.get("gap_to_tp")
    if gap is not None and gap != "":
        note = i18n.tp_note(
            code, gap, trade.get("mfe", 0.0), trade.get("exit_bar_peak")
        )
        if note:
            text += f"\n{note}"
    elif trade.get("tp_note"):
        text += f"\n{trade['tp_note']}"
    return text
