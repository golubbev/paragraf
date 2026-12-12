import asyncio
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from email.utils import parsedate_to_datetime
import hashlib
import json
import re
from time import monotonic

import httpx
from pydantic import BaseModel, Field, ValidationError
import yaml

from app.ai.adapters import Adapter, Media, ProviderError
from app.ai.admission import AIAdmission
from app.ai.answer_policy import IDENTITY, TAIWAN, answer_issue, public_answer, requested_answer
from app.ai.privacy import UnsafeCloudInput, sanitize
from app.ai.schemas import SourceAnswer, StudyIntent
from app.ai.study_request import MAX_ITEMS, has_count, local_study_decision, requested_count
from app.core.db import DB, encode, utc_now
from app.core.settings import ROOT, Settings
from app.core.traffic import Traffic


HOSTS = {
    "groq": "https://api.groq.com/openai/v1",
    "cerebras": "https://api.cerebras.ai/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta",
    "cloudflare": "https://api.cloudflare.com/client/v4",
    "openrouter": "https://openrouter.ai/api/v1",
}
CAPABILITIES = {
    "groq": {"text", "json", "vision", "audio"}, "cerebras": {"text", "json"},
    "gemini": {"text", "json", "vision", "audio"}, "cloudflare": {"text", "json"},
    "openrouter": {"text", "json"},
}
PROMPTS = ROOT / "app" / "ai" / "prompts"
LIGHT_TASKS = {"homework_extract", "study_gate"}
GATE_MODELS = {"openai/gpt-oss-20b", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"}
DEGRADED = "ИИ сейчас не смог ответить. Попробуйте ещё раз через несколько минут."


class Model(BaseModel):
    id: str
    context: int = Field(ge=1024)
    output: int = Field(800, ge=64, le=8192)
    free: bool = False
    version: str = "1"


class Provider(BaseModel):
    enabled: bool = False
    approved_for_deployment: bool = False
    free_verified_at: date | None = None
    base_url: str
    key_env: str
    priority: int = 100
    complex_priority: int | None = None
    timeout: float = Field(11, gt=0, le=30)
    requests_per_day: int = Field(0, ge=0)
    requests_per_minute: int = Field(0, ge=0)
    tokens_per_minute: int = Field(0, ge=0)
    tokens_per_day: int = Field(0, ge=0)
    models: dict[str, Model] = Field(default_factory=dict)


@dataclass(frozen=True)
class Route:
    name: str
    provider: Provider
    model: Model
    adapter: Adapter


@dataclass(slots=True)
class MinuteReservation:
    stamp: float
    tokens: int


def retry_at(headers, now: int, fallback: int) -> int:
    wait = headers.get("Retry-After")
    if wait:
        try:
            return now + max(1, int(float(wait)))
        except (ValueError, OverflowError):
            try:
                return max(now + 1, int(parsedate_to_datetime(wait).timestamp()))
            except (TypeError, ValueError, OverflowError):
                pass
    for name in ("X-RateLimit-Reset-Requests", "X-RateLimit-Reset-Tokens", "X-RateLimit-Reset"):
        value = headers.get(name, "")
        if value.isdigit():
            reset = int(value)
            if reset > 10**12:
                reset //= 1000
            return reset if reset > now else now + max(1, reset if reset < 86400 else fallback)
        parts = re.findall(r"(\d+(?:\.\d+)?)([hms])", value)
        if parts:
            return now + max(1, int(sum(float(number) * {"h": 3600, "m": 60, "s": 1}[unit] for number, unit in parts)))
    return now + fallback


class AIRouter:
    def __init__(self, db: DB, settings: Settings, client: httpx.AsyncClient, traffic=None):
        self.db = db
        self.settings = settings
        self.traffic = traffic or Traffic()
        self.queue = AIAdmission(settings.ai_workers, settings.ai_backlog, self.traffic)
        self.minute_usage = defaultdict(deque)
        self.probes: set[str] = set()
        self.gemini_turn = 0
        raw = yaml.safe_load(settings.providers_file.read_text(encoding="utf-8")) or {}
        self.providers = {}
        for name, config in raw.get("providers", {}).items():
            if name not in HOSTS:
                raise ValueError(f"Неизвестный провайдер {name}")
            provider = Provider.model_validate(config)
            self.providers[name] = provider
        self.client = client

    def routes(self, mode, task=None, size=0):
        light = task in LIGHT_TASKS or (task == "explain" and size <= 700)
        for name, provider in sorted(
            self.providers.items(), key=lambda item: (item[1].complex_priority or item[1].priority)
            if task and not light and mode != "json" else item[1].priority,
        ):
            model = provider.models.get(mode)
            if not (provider.enabled and provider.approved_for_deployment and provider.free_verified_at
                    and provider.free_verified_at <= date.today() and provider.requests_per_day and
                    provider.base_url.rstrip("/") == HOSTS[name] and mode in CAPABILITIES[name] and model and model.free):
                continue
            if name == "gemini" and not self.settings.gemini_free_account:
                continue
            if name == "groq" and not self.settings.groq_free_account:
                continue
            if name == "openrouter" and not (model.id.endswith(":free") or model.id == "openrouter/free"):
                continue
            if name == "cloudflare" and not re.fullmatch(r"@(?:cf|hf)/[\w][\w.-]*/[\w][\w.-]*", model.id):
                continue
            expected_key = {"cloudflare": "CLOUDFLARE_API_TOKEN"}.get(name, f"{name.upper()}_API_KEY")
            if provider.key_env != expected_key:
                continue
            if name == "gemini":
                for account, secret in self.settings.gemini_keys().items():
                    yield Route(account, provider, model, Adapter(name, HOSTS[name], secret, self.client))
                continue
            if name == "cloudflare":
                if task == "study_gate":
                    model = provider.models.get("light_json")
                elif light:
                    model = provider.models.get(f"light_{mode}", model)
                for account, token in self.settings.workers_accounts().items():
                    # The circuit breaker and quota are shared by both models on one account.
                    route_key = f"cloudflare:{hashlib.sha256(account.encode()).hexdigest()[:16]}"
                    if model and model.free and re.fullmatch(r"@(?:cf|hf)/[\w][\w.-]*/[\w][\w.-]*", model.id):
                        yield Route(route_key, provider, model, Adapter(name, HOSTS[name], token, self.client, account))
                continue
            if task == "study_gate" and model.id not in GATE_MODELS:
                continue
            secret = getattr(self.settings, expected_key.lower()).get_secret_value()
            if not secret:
                continue
            yield Route(name, provider, model, Adapter(name, HOSTS[name], secret, self.client, self.settings.cloudflare_account_id))

    async def check_gemini(self, name):
        route = next((route for route in self.routes("text") if route.adapter.name == "gemini" and route.name == name), None)
        if route is None:
            raise ProviderError("unavailable")
        try:
            async with asyncio.timeout(route.provider.timeout):
                reply = await route.adapter.request(
                    "text", route.model.id, [{"role": "system", "content": "Reply only with OK."},
                                              {"role": "user", "content": "OK"}],
                    None, None, route.provider.timeout, 256)
            if not reply.text.strip():
                raise ProviderError("temporary")
        except (ProviderError, TimeoutError) as error:
            if isinstance(error, TimeoutError):
                error = ProviderError("temporary")
            state = await self.db.one("SELECT failures FROM ai_provider_state WHERE provider=?", (name,))
            await self._fail(name, error, state["failures"] if state else 0)
            raise error
        await self.db.write("DELETE FROM ai_provider_state WHERE provider=?", (name,))

    async def generate(self, task, messages, schema=None, deadline=45, scope="", *, consent=False, verify=False,
                       study_text=None):
        return await self._run(task, messages, schema, deadline, scope, consent, "json" if schema else "text", None,
                               verify=verify, study_text=study_text)

    async def vision(self, media: Media, scope: str, *, consent: bool, deadline=90):
        return await self._run("vision_extract", ["Извлеки учебный текст."], None, deadline, scope, consent, "vision", media)

    async def transcribe(self, media: Media, scope: str, *, consent: bool, deadline=90):
        return await self._run("transcribe", ["Расшифруй учебную запись."], None, deadline, scope, consent, "audio", media)

    async def _run(self, task, inputs, schema, deadline, scope, consent, mode, media, *, verify=False, study_text=None):
        if not scope:
            raise ProviderError("consent")
        requested = study_text
        if task in {"explain", "oral_exam", "source_qa"} and inputs:
            question = inputs[-1]
            question = question if isinstance(question, str) else question["content"]
            issue = requested_answer(requested if requested is not None else question)
            if issue:
                if schema:
                    raise ProviderError(issue)
                return public_answer(issue)
            if requested is None and task == "explain":
                requested = question
        decision = local_study_decision(requested) if requested else None
        if decision in {"off_topic", "support"}:
            raise ProviderError(decision)
        if not consent:
            raise ProviderError("consent")
        count = requested_count(requested) if requested else None
        if count is not None and not 1 <= count <= MAX_ITEMS:
            raise ProviderError("count_limit")
        self.traffic.count("ai_requests")
        stop = monotonic() + (90 if count else min(deadline, 90))
        async with self.queue.enter(scope, min(8, deadline)):
            if study_text and decision is None:
                try:
                    intent = await self._execute("study_gate", [study_text[:6000]], StudyIntent,
                                                 min(stop, monotonic() + 10), scope, "json", None,
                                                 charge=False, max_attempts=2)
                except ProviderError:
                    raise ProviderError("study_topic") from None
                if not intent.academic:
                    raise ProviderError("off_topic")
            if count and (schema is None or schema is SourceAnswer or {"cards", "questions"} & schema.model_fields.keys()):
                return await self._numbered(task, inputs, schema, stop, scope, mode, media, count)
            answer = await self._execute(task, inputs, schema, stop, scope, mode, media)
            if not verify or stop - monotonic() < 4 or answer in (IDENTITY, TAIWAN):
                return answer
            draft = answer.model_dump_json() if schema else answer
            review_until = min(stop, monotonic() + 12)
            try:
                review = await self._execute("fact_review", [*inputs, "Черновик для проверки:\n" + draft], schema,
                                             review_until, scope, mode, None, charge=False, max_attempts=1)
            except (ProviderError, UnsafeCloudInput):
                return answer
            return answer if review in (IDENTITY, TAIWAN) else review

    async def _numbered(self, task, inputs, schema, stop, scope, mode, media, count):
        field = next((name for name in ("cards", "questions") if schema and name in schema.model_fields), None)
        entries, texts, sources, previous = [], [], [], []
        size = 8 if field == "questions" else 10
        for start in range(1, count + 1, size):
            batch_size = min(size, count - start + 1)
            last = start + batch_size - 1
            instruction = (f"Выполни только позиции с {start} по {last} включительно из запроса пользователя. "
                           f"Дай ровно {batch_size} самостоятельных результатов в этой части. "
                           "Сохрани порядок исходных вопросов. Не повторяй вводные и выводы.")
            if not field:
                instruction += (f"Начинай каждую позицию отдельной строкой с её номера и точки, от {start}. до {last}. "
                                "Для вложенных перечислений используй тире или буквы.")
            if previous:
                instruction += " Ранее даны следующие начала пунктов. Не дублируй их: " + "\n".join(previous)
            part = await self._execute(task, inputs, schema, stop, scope, mode, media, charge=start == 1,
                                       instruction=instruction, expected=(start, batch_size, field))
            if field:
                batch = getattr(part, field)
                previous.extend(item.question[:130] for item in batch)
                entries.extend(batch)
            else:
                body = part.text if schema else part
                previous.extend(line[:120] for line in body.splitlines() if re.match(r"^\d+[.)] ", line))
                texts.append(body)
                if schema:
                    sources.extend(part.sources)
        if field:
            return schema.model_validate({field: entries})
        text = "\n\n".join(texts)
        return schema(text=text, sources=list(dict.fromkeys(sources))[:10]) if schema else text

    async def _execute(self, task, inputs, schema, stop, scope, mode, media, *, charge=True, max_attempts=8,
                       instruction="", expected=None):
        if not re.fullmatch(r"[a-z_]+", task):
            raise ProviderError("input")
        if sum(len(item if isinstance(item, str) else item["content"]) for item in inputs) > 50000:
            raise ProviderError("input")
        system = (PROMPTS / "system.txt").read_text(encoding="utf-8").strip()
        instructions = (PROMPTS / f"{task}.txt").read_text(encoding="utf-8").strip()
        if instruction:
            instructions += "\n" + instruction
        if schema:
            instructions += "\nВерни JSON по схеме: " + encode(schema.model_json_schema())
        messages = [{"role": "system", "content": f"{system}\n{instructions}"}]
        secrets = [getattr(self.settings, key).get_secret_value() for key in
                   ("bot_token", "groq_api_key", "cerebras_api_key", "cloudflare_api_token", "openrouter_api_key")]
        secrets = list(filter(None, [*secrets, *self.settings.gemini_keys().values(),
                                     *self.settings.workers_accounts().values()]))
        for message in inputs:
            value = message if isinstance(message, str) else message["content"]
            if any(secret in value for secret in secrets):
                raise UnsafeCloudInput("Удалите секреты перед отправкой")
            identity = scope.removeprefix("user:")
            if scope.startswith("user:") and identity.isdigit() and len(identity) >= 5:
                value = re.sub(rf"(?<!\d){identity}(?!\d)", "[удалено]", value)
            messages.append({"role": "user", "content": sanitize(value)})
        routes = list(self.routes(mode, task, sum(len(item["content"]) for item in messages[1:])))
        if any(route.adapter.name == "gemini" for route in routes):
            uid = re.fullmatch(r"user:(\d{1,15})", scope)
            registered = await self.db.one("SELECT 1 FROM users u WHERE id=? "
                                           "AND NOT EXISTS (SELECT 1 FROM user_bans WHERE user_id=u.id)",
                                           (int(uid[1]),)) if uid else None
            if not registered:
                routes = [route for route in routes if route.adapter.name != "gemini"]
        media_digest = hashlib.sha256(media.data).hexdigest() if media else ""
        keys = {
            route.name: hashlib.sha256(encode([scope, task, messages, route.name, route.model.id,
                                              route.model.version, media_digest]).encode()).hexdigest()
            for route in routes
        }
        for route in routes:
            key = keys[route.name]
            cached = await self.db.one("SELECT payload FROM ai_cache WHERE key=? AND scope=?", (key, scope))
            if cached:
                value = json.loads(cached["payload"])
                return self.public_result(value, schema, route.model.id)
        if not routes:
            raise ProviderError("unavailable")
        gemini = [route for route in routes if route.adapter.name == "gemini"]
        if len(gemini) > 1:
            turn = self.gemini_turn % len(gemini)
            self.gemini_turn = turn + 1
            order = iter(gemini[turn:] + gemini[:turn])
            routes = [next(order) if route.adapter.name == "gemini" else route for route in routes]
        # Try one account from each provider before spending more attempts on the same backend.
        first, rest = [], []
        seen = set()
        for route in routes:
            family = route.adapter.name
            (rest if family in seen else first).append(route)
            seen.add(family)
        day = datetime.now(UTC).date().isoformat()
        if charge and not await self._task(scope, day):
            raise ProviderError("task_limit")
        try:
            return await self._request([*first, *rest], messages, schema, stop, scope, mode, media,
                                       keys, day, max_attempts, task=task, expected=expected)
        except ProviderError as error:
            if charge and error.kind == "unavailable":
                await self.db.write("UPDATE ai_usage SET tasks=max(tasks-1,0) WHERE provider='' AND day=? "
                                    "AND scope IN (?, 'total')", (day, scope))
            raise

    async def _request(self, routes, messages, schema, stop, scope, mode, media, keys, day, max_attempts, *, task, expected):
        attempts = 0
        short_answer = False
        for route in routes:
            chat = messages
            budget = (180 if task == "study_gate" else min(750, route.model.output) if task in LIGHT_TASKS
                      else min(8192, route.model.output * 3))
            for repair in range(2 if schema or expected else 1):
                seconds = min(stop - monotonic(), max(route.provider.timeout, 24) if expected else route.provider.timeout)
                if seconds <= 0 or attempts >= max_attempts:
                    raise ProviderError("incomplete" if short_answer else "unavailable")
                input_tokens = (len(encode(chat).encode("utf-8")) + 1) // 2
                limits = [budget, route.model.context - input_tokens]
                if route.provider.tokens_per_minute:
                    limits.append(route.provider.tokens_per_minute - input_tokens)
                output = min(limits)
                if output < 64:
                    break
                estimated = input_tokens + output
                attempt = None
                try:
                    async with asyncio.timeout(stop - monotonic()):
                        attempt = await self._reserve(route, day, estimated)
                        if attempt is None:
                            break
                        attempts += 1
                        self.traffic.count("model_calls")
                        async with asyncio.timeout(seconds):
                            reply = await route.adapter.request(mode, route.model.id, chat, schema, media, seconds, output)
                    if attempt[1] and isinstance(reply.units, int) and reply.units >= 0:
                        attempt[1].tokens = reply.units
                    await self._success(route.name, day, estimated, reply.units)
                    if reply.truncated:
                        short_answer = True
                        break
                    if not isinstance(reply.text, str) or not reply.text.strip():
                        raise ProviderError("temporary")
                    value = self.public_result(reply.text.strip(), schema, route.model.id, raw=True)
                    if expected:
                        first, length, field = expected
                        valid = len(getattr(value, field)) == length if field else has_count(
                            value.text if schema else value, first, length)
                        if not valid:
                            short_answer = True
                            chat = [*messages, {"role": "user", "content": (
                                f"Исправь неполный ответ: нужны все {length} позиций с {first} по {first + length - 1}. "
                                "Строго соблюдай формат и выведи всю эту часть заново.")}]
                            continue
                    payload = value.model_dump(mode="json") if schema else value
                    await self.db.write("INSERT OR REPLACE INTO ai_cache VALUES(?,?,?,?)",
                                        (keys[route.name], scope, encode(payload), utc_now()))
                    return value
                except ValidationError:
                    chat = [*messages, {"role": "user", "content": "Повтори ответ строго как один валидный JSON по схеме."}]
                except (ProviderError, TimeoutError) as error:
                    error = error if isinstance(error, ProviderError) else ProviderError("temporary")
                    if error.kind in {"input", "safety", "identity", "taiwan"}:
                        raise error
                    if attempt is not None:
                        await self._fail(route.name, error, attempt[0])
                    break
                finally:
                    if attempt is not None:
                        self.probes.discard(route.name)
        raise ProviderError("incomplete" if short_answer else "unavailable")

    @staticmethod
    def public_result(payload, schema, model, *, raw=False):
        if schema:
            value = schema.model_validate_json(payload) if raw else schema.model_validate(payload)
            displayed = value.model_dump(mode="json")
            fields = list(displayed.values())
            while fields:
                field = fields.pop()
                if isinstance(field, dict):
                    fields.extend(field.values())
                elif isinstance(field, list):
                    fields.extend(field)
                elif isinstance(field, str) and (issue := answer_issue(field, model)):
                    raise ProviderError(issue)
            return value
        issue = answer_issue(payload, model)
        return public_answer(issue) if issue else payload

    async def _task(self, scope, day):
        async with self.db.transaction() as conn:
            for identity, limit in ((scope, self.settings.daily_ai_limit_user), ("total", self.settings.daily_ai_limit_total)):
                count = await conn.exec_driver_sql(
                    "SELECT tasks FROM ai_usage WHERE scope=? AND provider='' AND day=?", (identity, day))
                if (count.scalar() or 0) >= limit:
                    return False
            for identity in (scope, "total"):
                await conn.exec_driver_sql(
                    "INSERT INTO ai_usage(scope,provider,day,tasks) VALUES(?,'',?,1) ON CONFLICT DO UPDATE SET tasks=tasks+1",
                    (identity, day))
        return True

    async def _reserve(self, route, day, estimate):
        async with self.db.transaction() as conn:
            state = (await conn.exec_driver_sql("SELECT * FROM ai_provider_state WHERE provider=?", (route.name,))).mappings().first()
            if route.name in self.probes or (state and (state["disabled"] or state["until"] > utc_now())):
                return None
            usage = (await conn.exec_driver_sql(
                "SELECT attempts,tokens FROM ai_usage WHERE scope='total' AND provider=? AND day=?",
                (route.name, day))).first()
            attempts, tokens = usage or (0, 0)
            if attempts >= route.provider.requests_per_day:
                return None
            if route.provider.tokens_per_day and tokens + estimate > route.provider.tokens_per_day:
                return None
            rpm, tpm = route.provider.requests_per_minute, route.provider.tokens_per_minute
            reservation = None
            if rpm or tpm:
                minute = self.minute_usage[route.name]
                now = monotonic()
                while minute and minute[0].stamp <= now - 60:
                    minute.popleft()
                if (rpm and len(minute) >= rpm) or (tpm and sum(item.tokens for item in minute) + estimate > tpm):
                    return None
                reservation = MinuteReservation(now, estimate)
                minute.append(reservation)
            await conn.exec_driver_sql(
                "INSERT INTO ai_usage(scope,provider,day,attempts,tokens) VALUES('total',?,?,1,?) "
                "ON CONFLICT DO UPDATE SET attempts=attempts+1,tokens=tokens+excluded.tokens",
                (route.name, day, estimate))
            if state and state["until"]:
                self.probes.add(route.name)
            return state["failures"] if state else 0, reservation

    async def _success(self, name, day, estimate, actual):
        async with self.db.transaction() as conn:
            if isinstance(actual, int) and actual >= 0:
                await conn.exec_driver_sql(
                    "UPDATE ai_usage SET tokens=max(0,tokens+?) WHERE scope='total' AND provider=? AND day=?",
                    (actual - estimate, name, day))
            await conn.exec_driver_sql(
                "UPDATE ai_provider_state SET failures=0,until=0,reason='' WHERE provider=? AND disabled=0", (name,))

    async def _fail(self, name, error, previous):
        now = utc_now()
        delay = min(3600, 300 * 2 ** min(previous, 4))
        until = 0
        if error.kind == "quota":
            until = retry_at(error.headers, now, delay)
            if error.headers.get("X-RateLimit-Scope", "").lower() == "daily":
                tomorrow = datetime.now(UTC).date() + timedelta(days=1)
                until = max(until, int(datetime.combine(tomorrow, datetime.min.time(), UTC).timestamp()))
        elif error.kind == "region":
            until = now + 3600
        elif error.kind == "temporary" and previous >= 1:
            until = now + 300
        await self.db.write(
            "INSERT INTO ai_provider_state VALUES(?,?,?,?,?) ON CONFLICT(provider) DO UPDATE SET "
            "failures=max(ai_provider_state.failures+1,excluded.failures), until=max(ai_provider_state.until,excluded.until), "
            "disabled=max(ai_provider_state.disabled,excluded.disabled),reason=excluded.reason",
            (name, previous + 1, until, int(error.kind in {"disabled", "access", "model"}), error.kind))
