"""Run opt-in, free-only provider benchmark for owner-supplied anonymized fixtures."""

import argparse
import asyncio
from datetime import datetime, UTC
import json
from pathlib import Path
import statistics
from time import perf_counter

import httpx

from app.ai.adapters import ProviderError
from app.ai.router import AIRouter
from app.ai.schemas import HomeworkDraft
from app.core.db import DB, migrate
from app.core.instance import instance_lock
from app.core.settings import Settings


async def run(settings, fixture, names):
    db = DB(settings)
    try:
        async with httpx.AsyncClient(follow_redirects=False, trust_env=False) as client:
            router = AIRouter(db, settings, client)
            approved = router.providers.copy()
            results = {}
            for name in names:
                if name not in approved:
                    raise ValueError(f"Неизвестный провайдер: {name}")
                router.providers = {name: approved[name]}
                models = {mode: [route.model.id for route in router.routes(mode)] for mode in ("text", "json")}
                if not all(models.values()):
                    results[name] = {"status": "нет подтверждённых бесплатных моделей для text и json"}
                    continue
                rows = []
                for key, items in fixture.items():
                    for i, example in enumerate(items):
                        started = perf_counter()
                        row = {"type": key, "index": i + 1}
                        try:
                            scope = f"benchmark:{name}:{key}:{i//10}:{datetime.now(UTC).date()}"
                            if key == "homework":
                                answer = await router.generate("homework_extract",
                                    [example["input"], "Дисциплины: " + json.dumps(example["disciplines"], ensure_ascii=False)],
                                    HomeworkDraft, scope=scope, consent=True)
                                result = answer.model_dump(mode="json")
                                row.update(valid_json=True, discipline_ok=result["discipline_id"] == example["discipline_id"],
                                           due_ok=result["due_date"] == example["due_date"], answer=result)
                            else:
                                answer = await router.generate("explain", [example["input"]], scope=scope, consent=True)
                                row.update(answer=answer, expected=example["expected"], human_review="pending")
                        except (ProviderError, ValueError) as error:
                            row["status"] = error.kind if isinstance(error, ProviderError) else type(error).__name__
                        row["seconds"] = round(perf_counter() - started, 3)
                        rows.append(row)
                successful = sorted(row["seconds"] for row in rows if "answer" in row)
                results[name] = {
                    "models": models, "success": len(successful), "cases": len(rows),
                    "median_seconds": statistics.median(successful) if successful else None,
                    "p95_seconds": successful[(95 * len(successful) + 99) // 100 - 1] if successful else None,
                    "valid_json_out_of_30": sum(row.get("valid_json", False) for row in rows),
                    "correct_discipline_out_of_30": sum(row.get("discipline_ok", False) for row in rows),
                    "correct_due_out_of_30": sum(row.get("due_ok", False) for row in rows), "rows": rows,
                }
            return results
    finally:
        await db.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", type=Path, required=True)
    parser.add_argument("--providers", nargs="+", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--run-approved-free", action="store_true", required=True)
    args = parser.parse_args()
    fixture = json.loads(args.fixture.read_text(encoding="utf-8"))
    if set(fixture) != {"homework", "law"} or len(fixture["homework"]) != 30 or len(fixture["law"]) != 10:
        parser.error("Нужны ровно 30 обезличенных ДЗ и 10 учебных вопросов по праву")
    for item in fixture["homework"]:
        if not {"input", "disciplines", "discipline_id", "due_date"} <= item.keys():
            parser.error("Проверьте поля домашнего задания")
    for item in fixture["law"]:
        if not {"input", "expected"} <= item.keys():
            parser.error("Проверьте поля вопроса по праву")
    settings = Settings()
    with instance_lock(settings.db_path.with_suffix(".lock")):
        migrate(settings)
        result = asyncio.run(run(settings, fixture, args.providers))
        args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
