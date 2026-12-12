import pytest

from agent_bridge.config import ConfigError, load_workers


def write_yaml(tmp_path, text):
    path = tmp_path / "workers.yaml"
    path.write_text(text)
    return str(path)


def test_load_valid_registry(tmp_path):
    path = write_yaml(
        tmp_path,
        """
mock:
  delay_seconds: 1.5
workers:
  - worker_id: w1
    machine: m1
    worker_type: remote-model
    model: some-model
    adapter: mock
    available: true
""",
    )
    cfg = load_workers(path)
    assert len(cfg.workers) == 1
    assert cfg.workers[0].worker_id == "w1"
    assert cfg.workers[0].machine == "m1"
    assert cfg.mock_defaults.delay_seconds == 1.5


def test_missing_file_raises(tmp_path):
    with pytest.raises(ConfigError):
        load_workers(str(tmp_path / "nope.yaml"))


def test_duplicate_worker_ids_raise(tmp_path):
    path = write_yaml(
        tmp_path,
        """
workers:
  - {worker_id: w1, machine: m}
  - {worker_id: w1, machine: m}
""",
    )
    with pytest.raises(ConfigError):
        load_workers(path)


def test_unsupported_adapter_raises(tmp_path):
    path = write_yaml(
        tmp_path,
        """
workers:
  - {worker_id: w1, machine: m, adapter: teleport}
""",
    )
    with pytest.raises(ConfigError):
        load_workers(path)


def test_empty_worker_id_raises(tmp_path):
    path = write_yaml(
        tmp_path,
        """
workers:
  - {worker_id: "  ", machine: m}
""",
    )
    with pytest.raises(ConfigError):
        load_workers(path)


def test_defaults_when_section_absent(tmp_path):
    path = write_yaml(tmp_path, "workers: []\n")
    cfg = load_workers(path)
    assert cfg.workers == []
    assert cfg.mock_defaults.delay_seconds == 2.0


def test_invalid_yaml_raises(tmp_path):
    path = write_yaml(tmp_path, "workers: [unclosed\n")
    with pytest.raises(ConfigError):
        load_workers(path)


def test_non_mapping_top_level_raises(tmp_path):
    path = write_yaml(tmp_path, "- just\n- a list\n")
    with pytest.raises(ConfigError):
        load_workers(path)