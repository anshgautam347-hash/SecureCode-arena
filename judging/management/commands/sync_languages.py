from django.core.management.base import BaseCommand

from judging import language_sync, runner
from judging.management.commands.seed_judging_demo import LANGUAGES
from judging.models import Language


class Command(BaseCommand):
    help = (
        "Read the language list from the configured Judge0 server and set the language IDs here to match "
        "(Python 3, Java, C, C++, JavaScript). Shows a plan by default; add --apply to save it."
    )

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Save the changes (otherwise only show them).")

    def handle(self, *args, **options):
        client = runner.get_client()
        if client is None:
            self.stdout.write(self.style.ERROR("No runner configured. Set JUDGE0_URL first (see the README)."))
            return
        try:
            offered = client.languages()
        except runner.RunnerError as exc:
            self.stdout.write(self.style.ERROR(f"Could not read the language list: {exc}"))
            return
        chosen = language_sync.pick_languages(offered)
        defaults = {slug: (name, mode, starter) for name, slug, _id, mode, starter in LANGUAGES}
        changes = 0
        for slug, label, _pattern in language_sync.FAMILIES:
            if slug not in chosen:
                self.stdout.write(self.style.WARNING(f"  {label}: the runner offers no matching language. Leave it disabled."))
                continue
            judge_id, runner_name = chosen[slug]
            existing = Language.objects.filter(slug=slug).first()
            if existing and existing.judge0_language_id == judge_id:
                self.stdout.write(f"  {label}: already id {judge_id} = {runner_name}")
                continue
            changes += 1
            verb = "set to" if existing else "create with"
            self.stdout.write(self.style.SUCCESS(f"  {label}: {verb} id {judge_id} = {runner_name}"))
            if options["apply"]:
                if existing:
                    existing.judge0_language_id = judge_id
                    existing.save(update_fields=["judge0_language_id"])
                else:
                    name, mode, starter = defaults.get(slug, (label, "text/plain", ""))
                    Language.objects.create(slug=slug, name=name, judge0_language_id=judge_id, editor_mode=mode,
                                            starter_code=starter, position=Language.objects.count())
        known = {item.get("id") for item in offered if isinstance(item, dict)}
        for language in Language.objects.filter(is_enabled=True):
            if language.slug not in chosen and language.judge0_language_id not in known:
                self.stdout.write(self.style.WARNING(f"  {language.name}: id {language.judge0_language_id} is not offered by this runner."))
        if not changes:
            self.stdout.write("Nothing to change.")
        elif options["apply"]:
            self.stdout.write(self.style.SUCCESS(f"Saved {changes} change(s)."))
        else:
            self.stdout.write("This was only a plan. Run again with --apply to save it.")
