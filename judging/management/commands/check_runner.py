from django.conf import settings
from django.core.management.base import BaseCommand

from judging import runner
from judging.models import Language


class Command(BaseCommand):
    help = "Check the configured Judge0 code runner and compare its languages with the ones configured here."

    def add_arguments(self, parser):
        parser.add_argument("--smoke", action="store_true",
                            help="Also run a tiny built-in 'print ok' program in every enabled language to prove the sandbox works.")

    def handle(self, *args, **options):
        client = runner.get_client()
        if client is None:
            self.stdout.write(self.style.ERROR(
                "No runner configured. Set JUDGE0_URL (see the README). Until then submissions are "
                "recorded as 'runner unavailable' and nothing is evaluated or scored."))
            return
        self.stdout.write(f"Runner URL: {client.base_url}")
        self.stdout.write("Credentials: " + ("sent with every request" if client.token else "none configured"))
        try:
            about = client.about() or {}
            available = client.languages()
        except runner.RunnerError as exc:
            self.stdout.write(self.style.ERROR(f"NOT REACHABLE: {exc}"))
            return
        self.stdout.write(self.style.SUCCESS(f"Reachable. Judge0 version: {about.get('version', 'unknown')}"))
        names = {item.get("id"): item.get("name") for item in available if isinstance(item, dict)}
        self.stdout.write(f"The runner offers {len(names)} languages.")
        problems = 0
        for language in Language.objects.order_by("name"):
            runner_name = names.get(language.judge0_language_id)
            if runner_name:
                self.stdout.write(f"  OK    {language.name}: id {language.judge0_language_id} = {runner_name}")
            else:
                problems += 1
                self.stdout.write(self.style.WARNING(
                    f"  MISSING {language.name}: id {language.judge0_language_id} is not offered by this runner"))
        if problems:
            self.stdout.write(self.style.WARNING("Fix the IDs in the admin (Languages). Available IDs:"))
            for lang_id, name in sorted(names.items()):
                self.stdout.write(f"    {lang_id}: {name}")
        if options["smoke"]:
            self.smoke(client)
        else:
            self.stdout.write("Note: this checks connectivity and language IDs. Add --smoke to also run a tiny test program in each language.")

    def smoke(self, client):
        """Run a constant 'print ok' program per language. Only our own fixed programs are sent."""
        import time
        from judging.language_sync import SMOKE_PROGRAMS
        languages = [l for l in Language.objects.filter(is_enabled=True).order_by("position", "name") if l.slug in SMOKE_PROGRAMS]
        if not languages:
            self.stdout.write(self.style.WARNING("No enabled language has a built-in smoke program (python, javascript, c, cpp, java)."))
            return
        jobs = [{"source_code": SMOKE_PROGRAMS[l.slug], "language_id": l.judge0_language_id, "stdin": "",
                 "cpu_time_limit": 5.0, "memory_limit_kb": 256 * 1024} for l in languages]
        try:
            tokens = client.submit_batch(jobs)
        except runner.RunnerError as exc:
            self.stdout.write(self.style.ERROR(f"Smoke test could not start: {exc}"))
            return
        self.stdout.write("Running a tiny test program in each language (compiled ones take a few seconds)...")
        results, deadline = {}, time.time() + 90
        while len(results) < len(tokens) and time.time() < deadline:
            try:
                found = client.get_batch([t for t in tokens if t not in results])
            except runner.RunnerError as exc:
                self.stdout.write(self.style.ERROR(f"Lost contact with the runner: {exc}"))
                return
            for token, info in found.items():
                if info["status_id"] not in runner.PENDING_IDS:
                    results[token] = info
            if len(results) < len(tokens):
                time.sleep(1)
        failures = 0
        for language, token in zip(languages, tokens):
            info = results.get(token)
            if info is None:
                failures += 1
                self.stdout.write(self.style.ERROR(f"  FAIL  {language.name}: no answer within 90 seconds"))
            elif info["status_id"] == runner.ACCEPTED and info["stdout"].strip() == "ok":
                self.stdout.write(self.style.SUCCESS(f"  PASS  {language.name}: ran correctly ({info['time_ms']} ms)"))
            else:
                failures += 1
                detail = (info.get("compile_output") or info.get("stderr") or info.get("message") or "").strip().splitlines()[:1]
                self.stdout.write(self.style.ERROR(f"  FAIL  {language.name}: status {info['status_id']} {detail[0] if detail else ''}"))
        self.stdout.write(self.style.SUCCESS("All languages work.") if not failures else self.style.ERROR(f"{failures} language(s) failed. See the README troubleshooting."))
