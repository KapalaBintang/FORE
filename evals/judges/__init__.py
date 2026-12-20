from pathlib import Path

FINDING_MATCH_PROMPT_VERSION = "finding_match_v1"
CITATION_CHECK_PROMPT_VERSION = "citation_check_v1"

_JUDGES_DIR = Path(__file__).resolve().parent


def load_judge_prompt(version: str) -> str:
    path = _JUDGES_DIR / f"{version}.txt"
    if not path.is_file():
        raise FileNotFoundError(f"Judge prompt not found: {path}")
    return path.read_text(encoding="utf-8").strip()
