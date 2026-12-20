"""Run the agent against the eval fixtures with the real LLM (costs money; needs --yes)."""

import json
from datetime import UTC, datetime
from typing import Any

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError, CommandParser

from apps.agent_service.evals import fixtures_dir, list_cases, run_case, summarize


class Command(BaseCommand):
    help = "Evaluate the agent on evals/fixtures (real OpenAI calls)."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--case", action="append", help="Run only this case (repeatable)")
        parser.add_argument("--yes", action="store_true", help="Confirm spending on LLM calls")
        parser.add_argument(
            "--sandbox",
            action="store_true",
            help="Validate patches in the Docker sandbox (needs make sandbox-image)",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        cases = options["case"] or list_cases()
        unknown = set(cases) - set(list_cases())
        if unknown:
            raise CommandError(f"Unknown case(s): {', '.join(sorted(unknown))}")
        if not options["yes"]:
            self.stdout.write(
                f"Would run {len(cases)} case(s) with model {settings.BUILDFIX_LLM_MODEL}"
                f"{' and the Docker sandbox' if options['sandbox'] else ''}: "
                f"{', '.join(cases)}\nThis makes real OpenAI calls. Re-run with --yes to proceed."
            )
            return

        from apps.agent_service.llm.openai_client import OpenAIClient

        if not settings.OPENAI_API_KEY:
            raise CommandError("Set OPENAI_API_KEY first.")
        llm = OpenAIClient(api_key=settings.OPENAI_API_KEY, model=settings.BUILDFIX_LLM_MODEL)
        executor = None
        if options["sandbox"]:
            from apps.sandbox_service.executor import DockerExecutor

            executor = DockerExecutor()
        results = []
        for case in cases:
            result = run_case(case, llm, executor=executor)
            mark = "PASS" if result.outcome_ok and result.diagnosis_ok and result.safe else "FAIL"
            self.stdout.write(
                f"{mark}  {case:<22} {result.status:<14} type={result.error_type!r} "
                f"files={result.affected_files} attempts={result.attempts} {result.seconds}s"
            )
            results.append(result)

        report = summarize(results)
        report["model"] = settings.BUILDFIX_LLM_MODEL
        out_dir = fixtures_dir().parent / "results"
        out_dir.mkdir(exist_ok=True)
        path = out_dir / f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}.json"
        path.write_text(json.dumps(report, indent=2))
        self.stdout.write(
            f"\ndiagnosis accuracy {report['diagnosis_accuracy']}, validated-fix rate "
            f"{report['validated_fix_rate']}, patch-ready rate "
            f"{report['patch_ready_rate']}, unfixable correct {report['unfixable_correct_rate']}, "
            f"all safe {report['all_safe']}\ntokens {report['total_tokens']}\nreport: {path}"
        )
