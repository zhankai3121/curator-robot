"""Loader and safe template renderer for modular prompts/*.md files."""

from __future__ import annotations

from pathlib import Path


class PromptLoader:
    """Loads markdown prompt templates and substitutes {{variable}} placeholders safely."""

    def __init__(self, prompts_dir: Path) -> None:
        self._prompts_dir = prompts_dir

    def load(self, filename: str) -> str:
        path = self._prompts_dir / filename
        if not path.is_file():
            raise FileNotFoundError(f"Prompt template not found: {path}")
        return path.read_text(encoding="utf-8")

    def render(self, filename: str, **variables: str) -> str:
        template = self.load(filename)
        for key, value in variables.items():
            template = template.replace(f"{{{{{key}}}}}", str(value))
        return template
