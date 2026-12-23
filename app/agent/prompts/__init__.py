from pathlib import Path

PROMPTS_DIR = Path(__file__).resolve().parent

CLASSIFY_PROMPT_VERSION = "classify_v1"
SYNTHESIZE_PROMPT_VERSION = "synthesize_v2"
VERIFY_PROMPT_VERSION = "verify_v1"


def load_agent_prompt(name: str) -> str:
    path = PROMPTS_DIR / f"{name}.txt"
    if not path.is_file():
        raise FileNotFoundError(f"Agent prompt template not found: {path}")
    return path.read_text(encoding="utf-8").strip()
