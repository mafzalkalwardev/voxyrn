"""Local LLM optional dependency messaging."""
from __future__ import annotations

import pytest


def test_missing_llama_cpp_gives_actionable_error(tmp_path, monkeypatch):
    model = tmp_path / "tiny.gguf"
    model.write_bytes(b"fake")
    monkeypatch.setenv("LOCAL_LLM_PATH", str(model))

    import builtins
    import src.local_llm as local_llm

    local_llm._LLM = None
    local_llm._LOADED_PATH = ""

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "llama_cpp" or name.startswith("llama_cpp."):
            raise ImportError("No module named llama_cpp")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    with pytest.raises(ImportError) as exc:
        local_llm.get_llama(str(model))
    message = str(exc.value)
    assert "requirements-llm.txt" in message
    assert "LLM_BACKEND=groq" in message
