"""Layered configuration: defaults < TOML file < local TOML file < environment.

The ``config_file`` fixture lives in conftest.py — the CLI tests load it too.
"""

import logging

import pytest
from pydantic import Field, ValidationError

from zenode import NodeConfig, TransportConfig, find_local_config_file
from zenode.config import (
    ENV_CONFIG_PATH,
    _parse_env_value,
    find_config_file,
    load_node_config,
    load_section,
    load_transport_config,
)
from zenode.errors import ConfigError


class NavConfig(NodeConfig):
    max_speed: float = 0.5
    hold_reasons: list[str] = Field(default_factory=list)


def test_defaults_without_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    transport = load_transport_config(env={})
    assert transport == TransportConfig()


def test_transport_from_file(config_file):
    transport = load_transport_config(config_file, env={})
    assert transport.mode == "client"
    assert transport.connect == ["tcp/10.0.0.1:7447"]
    assert transport.namespace == "robodog"


def test_node_section_kebab_normalized(config_file):
    cfg = load_node_config(NavConfig, "nav", config_file, env={})
    assert cfg.max_speed == 1.5


def test_env_overrides_file(config_file):
    cfg = load_node_config(NavConfig, "nav", config_file, env={"ZENODE_NAV__MAX_SPEED": "2.25"})
    assert cfg.max_speed == 2.25


def test_env_list_parsing(config_file):
    transport = load_transport_config(
        config_file,
        env={"ZENODE_TRANSPORT__CONNECT": "tcp/a:7447, tcp/b:7447"},
    )
    assert transport.connect == ["tcp/a:7447", "tcp/b:7447"]


def test_broken_other_section_does_not_affect_this_node(config_file):
    # [node.joy] contains garbage; nav must load fine regardless.
    cfg = load_node_config(NavConfig, "nav", config_file, env={})
    assert cfg.max_speed == 1.5


def test_unknown_key_rejected_for_own_section(config_file):
    class JoyConfig(NodeConfig):
        deadzone: float = 0.1

    with pytest.raises(ConfigError):
        load_node_config(JoyConfig, "joy", config_file, env={})


def test_missing_explicit_file_fails():
    with pytest.raises(ConfigError):
        load_transport_config("/nonexistent/zenode.toml", env={})


def test_zenoh_config_builds(config_file):
    transport = load_transport_config(config_file, env={})
    cfg = transport.to_zenoh_config()
    assert '"tcp/10.0.0.1:7447"' in cfg.get_json("connect/endpoints")


# ------------------------------------------------------------------ discovery


@pytest.mark.usefixtures("no_ambient_config")
def test_no_file_anywhere_is_not_an_error():
    assert find_config_file() is None


def test_default_file_found_in_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "zenode.toml").write_text("[transport]\nmode = 'client'\n")
    found = find_config_file(env={})
    assert found is not None and found.name == "zenode.toml"


def test_env_var_points_at_the_file(config_file):
    assert find_config_file(env={ENV_CONFIG_PATH: str(config_file)}) == config_file


def test_env_var_pointing_at_a_missing_file_fails():
    """A typo in $ZENODE_CONFIG must be loud, not silently fall back."""
    with pytest.raises(ConfigError, match=ENV_CONFIG_PATH):
        find_config_file(env={ENV_CONFIG_PATH: "/nonexistent/zenode.toml"})


def test_explicit_path_beats_the_env_var(config_file, tmp_path):
    other = tmp_path / "other.toml"
    other.write_text("[transport]\n")
    assert find_config_file(other, env={ENV_CONFIG_PATH: str(config_file)}) == other


# ----------------------------------------------------------- shared sections


class Geometry(NodeConfig):
    """A deployment fact two nodes must agree on, owned by neither."""

    wheel_radius: float = 0.05
    base_radius: float = 0.16


@pytest.fixture
def geometry_file(tmp_path):
    path = tmp_path / "zenode.toml"
    path.write_text(
        """
[geometry]
wheel-radius = 0.0485
base-radius = 0.1625

[node.motor]
max-speed = 1.0
"""
    )
    return path


def test_a_shared_section_loads_like_a_node_section(geometry_file):
    geometry = load_section(Geometry, "geometry", geometry_file, env={})
    assert geometry.wheel_radius == 0.0485  # kebab-case normalized, same as [node.*]
    assert geometry.base_radius == 0.1625


def test_a_shared_section_takes_env_overrides(geometry_file):
    geometry = load_section(
        Geometry, "geometry", geometry_file, env={"ZENODE_GEOMETRY__WHEEL_RADIUS": "0.06"}
    )
    assert geometry.wheel_radius == 0.06


def test_a_missing_shared_section_falls_back_to_defaults(config_file):
    assert load_section(Geometry, "geometry", config_file, env={}) == Geometry()


def test_a_dotted_section_descends(geometry_file):
    """``load_node_config`` is this, with the ``node.`` prefix applied for you."""

    class MotorConfig(NodeConfig):
        max_speed: float = 0.0

    assert load_section(MotorConfig, "node.motor", geometry_file, env={}).max_speed == 1.0


def test_a_shared_section_that_is_not_a_table_says_which(tmp_path):
    path = tmp_path / "zenode.toml"
    path.write_text("geometry = 3\n")
    with pytest.raises(ConfigError, match=r"\[geometry\] must be a table"):
        load_section(Geometry, "geometry", path, env={})


@pytest.mark.parametrize("section", ["", "node.", ".node"])
def test_an_empty_section_path_is_rejected(section, config_file):
    with pytest.raises(ConfigError, match="dotted path"):
        load_section(Geometry, section, config_file, env={})


# ---------------------------------------------------------------- malformed


def test_invalid_toml_names_the_file(tmp_path):
    path = tmp_path / "zenode.toml"
    path.write_text("[transport\nmode = 'peer'")
    with pytest.raises(ConfigError, match="invalid TOML"):
        load_transport_config(path, env={})


def test_transport_must_be_a_table(tmp_path):
    path = tmp_path / "zenode.toml"
    path.write_text("transport = 3\n")
    with pytest.raises(ConfigError, match=r"\[transport\] must be a table"):
        load_transport_config(path, env={})


def test_node_must_be_a_table_of_tables(tmp_path):
    path = tmp_path / "zenode.toml"
    path.write_text("node = 'nope'\n")
    with pytest.raises(ConfigError, match=r"\[node\] must be a table of tables"):
        load_node_config(NavConfig, "nav", path, env={})


def test_node_section_must_be_a_table(tmp_path):
    path = tmp_path / "zenode.toml"
    path.write_text("[node]\nnav = 7\n")
    with pytest.raises(ConfigError, match=r"\[node\.nav\] must be a table"):
        load_node_config(NavConfig, "nav", path, env={})


def test_wrong_type_in_file_is_a_config_error(tmp_path):
    path = tmp_path / "zenode.toml"
    path.write_text("[node.nav]\nmax-speed = 'fast'\n")
    with pytest.raises(ConfigError, match=r"invalid \[node\.nav\] configuration"):
        load_node_config(NavConfig, "nav", path, env={})


# ------------------------------------------------------------- env overrides


@pytest.mark.parametrize(
    "raw,expected",
    [
        pytest.param("2.5", 2.5, id="json-number"),
        pytest.param("true", True, id="json-bool"),
        pytest.param('["a","b"]', ["a", "b"], id="json-list"),
        pytest.param("a, b ,", ["a", "b"], id="comma-separated"),
        pytest.param("robodog", "robodog", id="bare-string"),
        pytest.param("", "", id="empty"),
    ],
)
def test_env_value_parsing(raw, expected):
    assert _parse_env_value(raw) == expected


@pytest.mark.usefixtures("no_ambient_config")
def test_env_descends_into_nested_models():
    transport = load_transport_config(env={"ZENODE_TRANSPORT__OVERRIDES__SCOUTING__DELAY": "500"})
    assert transport.overrides == {"scouting": {"delay": 500}}


def test_env_merges_with_file_rather_than_replacing(config_file):
    transport = load_transport_config(config_file, env={"ZENODE_TRANSPORT__MODE": "peer"})
    assert transport.mode == "peer"
    assert transport.namespace == "robodog"  # untouched keys survive


@pytest.mark.usefixtures("no_ambient_config")
def test_conflicting_env_overrides_are_rejected():
    """``X=1`` and ``X__Y=2`` cannot both be true; say so instead of guessing."""
    with pytest.raises(ConfigError, match="conflicting"):
        load_transport_config(
            env={
                "ZENODE_TRANSPORT__OVERRIDES": "1",
                "ZENODE_TRANSPORT__OVERRIDES__NESTED": "2",
            }
        )


def test_env_prefix_is_scoped_to_its_section(config_file):
    """``ZENODE_NAV__*`` must not bleed into ``[transport]``."""
    transport = load_transport_config(config_file, env={"ZENODE_NAV__NAMESPACE": "wrong"})
    assert transport.namespace == "robodog"


@pytest.mark.usefixtures("no_ambient_config")
def test_dashed_node_names_map_to_underscored_env_vars():
    """``[node.front-nav]`` is overridden by ``ZENODE_FRONT_NAV__*``."""
    cfg = load_node_config(NavConfig, "front-nav", env={"ZENODE_FRONT_NAV__MAX_SPEED": "3.0"})
    assert cfg.max_speed == 3.0


# ------------------------------------------------------------- zenoh config


def test_zenoh_config_carries_listen_and_timestamping():
    transport = TransportConfig(listen=["tcp/0.0.0.0:7447"])
    cfg = transport.to_zenoh_config()
    assert '"tcp/0.0.0.0:7447"' in cfg.get_json("listen/endpoints")
    assert cfg.get_json("timestamping/enabled") == "true"


def test_timestamping_false_is_deprecated_and_ignored(caplog: pytest.LogCaptureFixture):
    """Publish time is read from the HLC, so turning it off would silently disable max_age."""
    with caplog.at_level(logging.WARNING, logger="zenode.config"):
        transport = TransportConfig(timestamping=False)
    assert transport.timestamping is True
    assert transport.to_zenoh_config().get_json("timestamping/enabled") == "true"
    assert any("deprecated" in r.message for r in caplog.records)


def test_timestamping_true_stays_quiet(caplog: pytest.LogCaptureFixture):
    """Existing configs that spell out the default must not start warning."""
    with caplog.at_level(logging.WARNING, logger="zenode.config"):
        TransportConfig(timestamping=True)
    assert not caplog.records


@pytest.mark.parametrize("path", ["timestamping/enabled", "/timestamping/enabled", "timestamping"])
def test_overrides_cannot_turn_timestamping_off(path: str):
    with pytest.raises(ValidationError, match="timestamping"):
        TransportConfig(overrides={path: False})


def test_other_timestamping_overrides_still_pass():
    """Only the on/off switch is zenode's; zenoh's other timestamping knobs are not."""
    TransportConfig(overrides={"timestamping/drop_future_timestamp": True})


# -------------------------------------------------------------------- host


def test_host_defaults_to_empty_meaning_the_machines_own_name():
    """Empty is what tells `Node` to fall back to `socket.gethostname()`."""
    assert TransportConfig().host == ""


def test_host_comes_from_the_transport_section(tmp_path):
    path = tmp_path / "zenode.toml"
    path.write_text('[transport]\nhost = "jetson"\n')
    assert load_transport_config(path, env={}).host == "jetson"


def test_host_takes_an_env_override(tmp_path):
    """A container's hostname is a random hex id; the deployment supplies a name."""
    path = tmp_path / "zenode.toml"
    path.write_text('[transport]\nhost = "jetson"\n')
    transport = load_transport_config(path, env={"ZENODE_TRANSPORT__HOST": "jetson-perception"})
    assert transport.host == "jetson-perception"


def test_zenoh_config_applies_raw_overrides():
    """The escape hatch has to reach settings zenode does not model."""
    transport = TransportConfig(overrides={"scouting/multicast/interface": "eth0"})
    cfg = transport.to_zenoh_config()
    assert "eth0" in cfg.get_json("scouting/multicast/interface")


def test_the_transport_namespace_is_validated():
    """A namespace prefixes every key; one zenoh cannot route is caught at load."""
    from pydantic import ValidationError

    TransportConfig(namespace="fleet/robot1")
    with pytest.raises(ValidationError, match="namespace"):
        TransportConfig(namespace="fleet/*")


# ----------------------------------------------------------- local overrides


def test_local_file_overrides_transport_and_preserves_untouched_keys(config_file):
    local = config_file.with_name("zenode.local.toml")
    local.write_text('[transport]\nconnect = ["tcp/192.168.1.50:7447"]\n')

    transport = load_transport_config(config_file, env={})
    assert transport.connect == ["tcp/192.168.1.50:7447"]  # list replaced, not appended
    assert transport.mode == "client"  # untouched key from main file survives
    assert transport.namespace == "robodog"


def test_local_file_can_clear_a_list_from_main_file(config_file):
    local = config_file.with_name("zenode.local.toml")
    local.write_text("[transport]\nconnect = []\n")

    transport = load_transport_config(config_file, env={})
    assert transport.connect == []


def test_local_file_overrides_node_and_shared_sections(geometry_file):
    local = geometry_file.with_name("zenode.local.toml")
    local.write_text("[geometry]\nwheel-radius = 0.052\n\n[node.motor]\nmax-speed = 0.4\n")

    geometry = load_section(Geometry, "geometry", geometry_file, env={})
    assert geometry.wheel_radius == 0.052
    assert geometry.base_radius == 0.1625

    class MotorConfig(NodeConfig):
        max_speed: float = 0.0

    motor = load_node_config(MotorConfig, "motor", geometry_file, env={})
    assert motor.max_speed == 0.4


def test_precedence_defaults_main_local_env(config_file):
    local = config_file.with_name("zenode.local.toml")
    local.write_text('[transport]\nconnect = ["tcp/192.168.1.50:7447"]\nhost = "laptop"\n')

    transport = load_transport_config(
        config_file,
        env={"ZENODE_TRANSPORT__CONNECT": '["tcp/10.9.9.9:7447"]'},
    )
    assert transport.connect == ["tcp/10.9.9.9:7447"]  # env beats local
    assert transport.host == "laptop"  # local beats default
    assert transport.namespace == "robodog"  # main beats default
    assert transport.timestamping is True  # model default


def test_local_file_deep_merges_nested_tables_across_key_spellings(tmp_path):
    """Kebab-case in main + snake_case in local must merge, not drop sibling keys."""

    class PidGains(NodeConfig):
        kp: float = 0.0
        ki: float = 0.0
        kd: float = 0.0

    class ControllerConfig(NodeConfig):
        pid_gains: PidGains = Field(default_factory=PidGains)

    main = tmp_path / "zenode.toml"
    main.write_text("[node.ctrl.pid-gains]\nkp = 1.0\nki = 0.2\n")
    (tmp_path / "zenode.local.toml").write_text("[node.ctrl.pid_gains]\nkp = 2.5\nkd = 0.05\n")

    cfg = load_node_config(ControllerConfig, "ctrl", main, env={})
    assert cfg.pid_gains == PidGains(kp=2.5, ki=0.2, kd=0.05)


def test_local_file_deep_merges_transport_overrides(tmp_path):
    main = tmp_path / "zenode.toml"
    main.write_text('[transport.overrides]\n"a/b" = 1\n"c/d" = 2\n')
    (tmp_path / "zenode.local.toml").write_text('[transport.overrides]\n"c/d" = 9\n"e/f" = 3\n')

    transport = load_transport_config(main, env={})
    assert transport.overrides == {"a/b": 1, "c/d": 9, "e/f": 3}


def test_local_sibling_uses_custom_config_stem_and_env_var(tmp_path):
    main = tmp_path / "rover.toml"
    main.write_text('[transport]\nnamespace = "rover"\nmode = "client"\n')
    local = tmp_path / "rover.local.toml"
    local.write_text('[transport]\nmode = "peer"\n')

    assert find_local_config_file(main, env={}) == local
    assert find_local_config_file(env={ENV_CONFIG_PATH: str(main)}) == local
    assert load_transport_config(env={ENV_CONFIG_PATH: str(main)}).mode == "peer"


def test_explicit_local_file_does_not_chain_into_double_local(tmp_path):
    local = tmp_path / "zenode.local.toml"
    local.write_text('[transport]\nhost = "bench"\n')
    (tmp_path / "zenode.local.local.toml").write_text('[transport]\nhost = "wrong"\n')

    assert find_local_config_file(local, env={}) is None
    assert load_transport_config(local, env={}).host == "bench"


def test_standalone_local_file_in_cwd_applies_over_defaults(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    local = tmp_path / "zenode.local.toml"
    local.write_text('[transport]\nconnect = ["tcp/192.168.1.50:7447"]\n')

    assert find_config_file(env={}) is None
    assert find_local_config_file(env={}) == local.relative_to(tmp_path)
    transport = load_transport_config(env={})
    assert transport.connect == ["tcp/192.168.1.50:7447"]
    assert transport.mode == "peer"


@pytest.mark.usefixtures("no_ambient_config")
def test_no_local_file_returns_none():
    assert find_local_config_file(env={}) is None


def test_empty_local_file_is_a_noop(config_file):
    config_file.with_name("zenode.local.toml").write_text("")
    transport = load_transport_config(config_file, env={})
    assert transport.connect == ["tcp/10.0.0.1:7447"]


def test_broken_other_section_in_local_file_does_not_affect_this_node(config_file):
    config_file.with_name("zenode.local.toml").write_text(
        "[node.joy]\nnot-a-real-field = 42\n\n[node.nav]\nmax-speed = 0.75\n"
    )
    cfg = load_node_config(NavConfig, "nav", config_file, env={})
    assert cfg.max_speed == 0.75


def test_unknown_key_in_local_file_is_rejected(config_file):
    config_file.with_name("zenode.local.toml").write_text("[node.nav]\ntypo-key = 1\n")
    with pytest.raises(ConfigError, match=r"invalid \[node\.nav\] configuration"):
        load_node_config(NavConfig, "nav", config_file, env={})


def test_invalid_toml_in_local_file_names_the_local_file(config_file):
    config_file.with_name("zenode.local.toml").write_text("[transport\nmode = 'peer'")
    with pytest.raises(ConfigError, match=r"invalid TOML.*zenode\.local\.toml"):
        load_transport_config(config_file, env={})


def test_non_table_section_in_local_file_is_rejected(config_file):
    config_file.with_name("zenode.local.toml").write_text("transport = 3\n")
    with pytest.raises(ConfigError, match=r"\[transport\] must be a table.*zenode\.local\.toml"):
        load_transport_config(config_file, env={})
