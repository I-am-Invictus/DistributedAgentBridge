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


def test_manager_section_absent_is_none(tmp_path):
    path = write_yaml(tmp_path, "workers: []\n")
    cfg = load_workers(path)
    assert cfg.manager is None


def test_manager_section_valid(tmp_path):
    path = write_yaml(
        tmp_path,
        """
workers: []
manager:
  url: http://127.0.0.1:4100
  worker_id: mgr
  directory: /srv/repo
  username_env: MGR_USER
  password_env: MGR_PASS
  timeout: 12
  wait_timeout: 60
  packet_budget_bytes: 4096
  event_kinds:
    - task.review_requested
    - task.blocked
  poll_interval_seconds: 3
  debounce_seconds: 1.5
  consumer_prefix: mgr
  max_batch_size: 5
""",
    )
    cfg = load_workers(path)
    m = cfg.manager
    assert m is not None
    assert m.url == "http://127.0.0.1:4100"
    assert m.worker_id == "mgr"
    assert m.directory == "/srv/repo"
    assert m.username_env == "MGR_USER"
    assert m.password_env == "MGR_PASS"
    assert m.timeout == 12.0
    assert m.wait_timeout == 60.0
    assert m.packet_budget_bytes == 4096
    assert m.event_kinds == ["task.review_requested", "task.blocked"]
    assert m.poll_interval_seconds == 3.0
    assert m.debounce_seconds == 1.5
    assert m.consumer_prefix == "mgr"
    assert m.max_batch_size == 5


def test_manager_section_defaults(tmp_path):
    path = write_yaml(
        tmp_path,
        """
workers: []
manager:
  url: http://127.0.0.1:4100
""",
    )
    cfg = load_workers(path)
    m = cfg.manager
    assert m is not None
    assert m.worker_id == "manager"
    assert m.username_env == "OPENCODE_MANAGER_USERNAME"
    assert m.password_env == "OPENCODE_MANAGER_PASSWORD"
    assert m.packet_budget_bytes == 8192
    assert m.consumer_prefix == "manager"
    assert m.max_batch_size == 20
    # default event kinds mirror the dispatcher default
    assert "task.review_requested" in m.event_kinds
    assert "task.integration_pending" in m.event_kinds


def test_manager_missing_url_raises(tmp_path):
    path = write_yaml(
        tmp_path,
        """
workers: []
manager:
  worker_id: mgr
""",
    )
    with pytest.raises(ConfigError):
        load_workers(path)


def test_manager_non_mapping_raises(tmp_path):
    path = write_yaml(
        tmp_path,
        """
workers: []
manager: just-a-string
""",
    )
    with pytest.raises(ConfigError):
        load_workers(path)


def test_manager_bad_event_kinds_raises(tmp_path):
    path = write_yaml(
        tmp_path,
        """
workers: []
manager:
  url: http://127.0.0.1:4100
  event_kinds: not-a-list
""",
    )
    with pytest.raises(ConfigError):
        load_workers(path)


def test_manager_bad_numeric_raises(tmp_path):
    path = write_yaml(
        tmp_path,
        """
workers: []
manager:
  url: http://127.0.0.1:4100
  timeout: fast
""",
    )
    with pytest.raises(ConfigError):
        load_workers(path)


def test_manager_build_adapter(tmp_path):
    from agent_bridge.manager.opencode_adapter import OpenCodeManagerAdapter

    path = write_yaml(
        tmp_path,
        """
workers: []
manager:
  url: http://127.0.0.1:4100
  worker_id: mgr
""",
    )
    cfg = load_workers(path)
    adapter = cfg.manager.build_adapter()
    assert isinstance(adapter, OpenCodeManagerAdapter)
    assert adapter.worker_id == "mgr"