import _bootstrap  # noqa: F401, I001

import json
from pathlib import Path

from PIL import Image

from manga_translator.config import Config, Translator, TranslatorConfig
from manga_translator.manga_translator import MangaTranslator
from manga_translator.utils.path_manager import get_json_path


def _translator(**params) -> MangaTranslator:
    return MangaTranslator(
        params={
            "translator": "none",
            "use_gpu": False,
            "filter_text_enabled": False,
            **params,
        }
    )


def _config() -> Config:
    return Config(translator=TranslatorConfig(translator=Translator.openai))


def _save_info(output_dir: Path) -> dict:
    return {
        "output_folder": str(output_dir),
        "format": None,
        "overwrite": False,
        "input_folders": set(),
    }


def _saved_image(path: Path) -> bytes:
    Image.new("RGB", (5, 6), "blue").save(path)
    return path.read_bytes()


def _write_history(image_path: Path, text: str, translation: str) -> None:
    json_path = Path(get_json_path(str(image_path), create_dir=True))
    json_path.write_text(
        json.dumps(
            {
                str(image_path): {
                    "regions": [
                        {
                            "text": text,
                            "translation": translation,
                            "lines": [[[0, 0], [1, 0], [1, 1], [0, 1]]],
                        }
                    ]
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
