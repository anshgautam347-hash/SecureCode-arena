"""Pick the right language IDs from what the configured Judge0 server actually offers.

IDs differ between Judge0 versions, so they are never assumed: they are read from the runner's /languages list.
"""
import re

# slug, display name, pattern for the runner's language NAME (group 1 is the version)
FAMILIES = [
    ("python", "Python 3", re.compile(r"^Python \((3\.[\d.]+)\)$")),
    ("java", "Java", re.compile(r"^Java \(OpenJDK ([\d.]+)\)$")),
    ("c", "C", re.compile(r"^C \(GCC ([\d.]+)\)$")),
    ("cpp", "C++", re.compile(r"^C\+\+ \(GCC ([\d.]+)\)$")),
    ("javascript", "JavaScript (Node.js)", re.compile(r"^JavaScript \(Node\.js ([\d.]+)\)$")),
]


def _version(text):
    return tuple(int(part) for part in text.split(".") if part.isdigit())


def pick_languages(runner_languages):
    """{slug: (judge0_id, runner_name)} choosing the NEWEST matching version for each family; missing ones are omitted."""
    best = {}
    for item in runner_languages:
        if not isinstance(item, dict) or "id" not in item or "name" not in item:
            continue
        for slug, _label, pattern in FAMILIES:
            match = pattern.match(str(item["name"]).strip())
            if match:
                version = _version(match.group(1))
                if slug not in best or version > best[slug][0]:
                    best[slug] = (version, int(item["id"]), item["name"])
    return {slug: (found[1], found[2]) for slug, found in best.items()}


# A tiny program per language that prints "ok", used by `check_runner --smoke`.
SMOKE_PROGRAMS = {
    "python": 'print("ok")\n',
    "javascript": 'console.log("ok");\n',
    "c": '#include <stdio.h>\nint main(void) { puts("ok"); return 0; }\n',
    "cpp": '#include <iostream>\nint main() { std::cout << "ok" << std::endl; return 0; }\n',
    "java": 'public class Main { public static void main(String[] args) { System.out.println("ok"); } }\n',
}
