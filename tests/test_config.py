from pathlib import Path
import tomllib

from conftest import plugin


def test_example_and_webui():
    app = plugin.create_plugin()
    sample = (Path(__file__).resolve().parents[1] / "config.example.toml").read_text(encoding="utf-8")
    assert tomllib.loads(sample) == app.get_default_config()
    schema = app.get_webui_config_schema()["sections"]
    for name in ("private", "group"):
        fields = schema[name]["fields"]
        assert {"enabled", "list_mode", "ids", "mode", "theme", "daily", "time", "recipients"} <= fields.keys()
        assert fields["list_mode"]["default"] == "whitelist"
        assert not fields["ids"]["default"]
    assert not schema["group"]["fields"]["enabled"]["default"]
    for key, section in schema.items():
        assert section["title"] != key
        assert all(field["label"] != name for name, field in section["fields"].items())
