# zenode

**Typed node framework for distributed robot systems on [Eclipse Zenoh](https://zenoh.io).**

zenode is a thin layer between raw Zenoh and a full robotics framework.
Independent processes ("nodes") are coupled only through a typed topic contract, while the runtime handles session bootstrap, asyncio dispatch, configuration, presence, health, and graceful shutdown.

No launch system, no IDL/codegen, no coordinator, you can start processes however you like and let Zenoh connect them.

## Install

Requires Python ≥ 3.11. Only `eclipse-zenoh` and `pydantic` are required at runtime.

```bash
pip install zenode
# Optional OpenTelemetry spans:
pip install 'zenode[otel]'
```

## Quick start

Define a shared contract (`TopicSet`) and wire nodes declaratively:

```python
from pydantic import BaseModel
from zenode import Node, NodeConfig, Service, Topic, TopicSet, every, publish, run, serve, subscribe
from zenode.msgs import Empty, Pose2D, Twist


class BatteryState(BaseModel):
    voltage: float
    soc: float  # 0.0–1.0


class RobotTopics(TopicSet):
    cmd_vel = Topic("command/cmd_vel", Twist, max_age=0.5)
    pose = Topic("state/pose", Pose2D)
    battery = Topic("state/battery", BatteryState, latched=True)


class RobotServices(TopicSet):
    reset_pose = Service("nav/reset_pose", request=Empty, reply=Empty)


class NavConfig(NodeConfig):
    control_rate_hz: float = 15.0


class Nav(Node):
    name = "nav"
    config: NavConfig  # loaded from [node.nav] + ZENODE_NAV__* env

    cmd = publish(RobotTopics.cmd_vel)

    @subscribe(RobotTopics.pose, mode="latest")
    async def on_pose(self, msg: Pose2D) -> None: ...

    @serve(RobotServices.reset_pose)
    async def on_reset(self, req: Empty) -> Empty:
        return Empty()

    @every("control_rate_hz", unit="hz", on_error="stop")
    async def tick(self) -> None:
        self.cmd.put(Twist())


if __name__ == "__main__":
    run(Nav)
```

## Key features

- **Typed contracts**: Shared `Topic` / `Service` definitions with Pydantic or `bytes` payloads, namespaces, latching, `max_age`, and QoS.
- **Declarative async nodes**: `publish()`, `@subscribe`, `@serve`, and `@every` with backpressure, silence detection, and TOML/env config.
- **Observability & CLI**: Structured logs, health heartbeats, W3C tracing, `zenode` CLI inspection, and Prometheus/Loki/OTLP export.
- **Shared memory**: Zero-copy large payloads via `Topic(..., shm=True)`.
- **In-process testing**: Typed node and message tests via `zenode.testing.harness()`, no broker needed.

## Examples

Run the minimal two-node example from a checkout:

```bash
uv sync
uv run python examples/talker.py    # terminal 1
uv run python examples/listener.py  # terminal 2
```

For a full multi-node system (7 nodes, watchdog, latched estop, shared-memory camera, CLI walkthrough), see [`examples/rover`](examples/rover/README.md).

## Documentation

Full guides and API reference: **[hse-deb-robodog.github.io/zenode](https://hse-deb-robodog.github.io/zenode/)**

- [Getting started](docs/index.md) · [Contracts](docs/contracts.md) · [Nodes](docs/nodes.md) · [Configuration](docs/configuration.md)
- [Testing](docs/testing.md) · [CLI](docs/cli.md) · [Observability](docs/open-telemetry.md) · [Shared memory](docs/shared-memory.md) · [Conventions](docs/conventions.md)

## Status

Early (`0.2.x`): APIs may still change. Licensed under [Apache-2.0](LICENSE).
