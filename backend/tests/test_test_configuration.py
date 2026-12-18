"""The unit suite must initialize a safe, repeatable configuration."""

import json
import os
import shutil
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from app.chat import chat_context
from app.core import config as config_module
from app.core.config import settings


BACKEND_DIR = Path(__file__).resolve().parents[1]


def test_unit_suite_ignores_inherited_limits_and_external_storage():
	# Import conftest in a fresh process: its environment setup must precede
	# the first import of app.core.config, even with hostile inherited settings.
	script = """
import importlib.util, json, shutil
spec = importlib.util.spec_from_file_location('isolated_conftest', 'tests/conftest.py')
conftest = importlib.util.module_from_spec(spec)
spec.loader.exec_module(conftest)
from app.core.config import settings
from app.core.database import engine
print(json.dumps({
    'limits': [settings.max_input_tokens, settings.chat_context_budget,
               settings.history_token_budget, settings.max_output_tokens,
               settings.branch_summary_max_output_tokens],
    'storage': settings.file_storage_driver,
    'database_is_temporary': str(conftest.TEST_DIR) in settings.database_url,
    'upload_is_temporary': str(conftest.TEST_DIR) in str(settings.upload_dir),
    'groq_key_is_test_only': settings.groq_api_key == 'test-key',
    'gemini_key_is_empty': not settings.gemini_api_key,
}))
engine.dispose()
shutil.rmtree(conftest.TEST_DIR, ignore_errors=True)
"""
	environment = {
		"PATH": os.environ.get("PATH", ""),
		"PYTHONPATH": str(BACKEND_DIR),
		"MAX_INPUT_TOKENS": "17",
		"CHAT_CONTEXT_BUDGET": "19",
		"HISTORY_TOKEN_BUDGET": "23",
		"MAX_OUTPUT_TOKENS": "29",
		"BRANCH_SUMMARY_MAX_OUTPUT_TOKENS": "31",
		"FILE_STORAGE_DRIVER": "s3",
		"DATABASE_URL": "sqlite:////tmp/p1-test-must-not-use.db",
	}
	result = subprocess.run([sys.executable, "-c", script], cwd=BACKEND_DIR,
		env=environment, capture_output=True, text=True, check=True)
	assert json.loads(result.stdout) == {
		"limits": [100000, 100000, 72000, 4096, 1024],
		"storage": "local",
		"database_is_temporary": True,
		"upload_is_temporary": True,
		"groq_key_is_test_only": True,
		"gemini_key_is_empty": True,
	}


def test_explicit_settings_override_is_scoped(monkeypatch):
	original = chat_context.settings
	with monkeypatch.context() as patch:
		patch.setattr(chat_context, "settings", replace(original, chat_context_budget=225))
		assert chat_context.settings.chat_context_budget == 225
	assert chat_context.settings is original
	assert settings.chat_context_budget == 100000


@pytest.mark.parametrize(("disabled", "expected_budget"), [(False, 321), (True, 100000)])
def test_development_loads_synthetic_dotenv_unless_explicitly_disabled(tmp_path, disabled, expected_budget):
	backend = tmp_path / "backend"
	core = backend / "app" / "core"
	core.mkdir(parents=True)
	(backend / "app" / "__init__.py").touch()
	(core / "__init__.py").touch()
	shutil.copyfile(config_module.__file__, core / "config.py")
	(backend / ".env").write_text("APP_ENV=development\nCHAT_CONTEXT_BUDGET=321\n", encoding="utf-8")
	environment = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(backend)}
	if disabled:
		environment["PYTHON_DOTENV_DISABLED"] = "1"
	result = subprocess.run([sys.executable, "-c",
		"from app.core.config import settings; print(settings.chat_context_budget)"],
		cwd=backend, env=environment, capture_output=True, text=True, check=True)
	assert int(result.stdout.strip()) == expected_budget
